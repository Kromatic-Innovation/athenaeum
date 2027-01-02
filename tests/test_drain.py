"""Tests for the backlog-drain ETA advisor + `athenaeum drain` (issue athenaeum#470).

Covers the pure estimators (rate from ledger, fallback path, tokens/file, the
price table with the athenaeum#236 batch discount), the advisor threshold logic, the
drain pre-flight guards (missing API key, batch+finite-deadline, missing --yes),
the cumulative-cost drain loop (empty backlog / drains-to-empty / ceiling stop /
zero-progress stop), the ledger `files_processed` roundtrip, the
`librarian.drain_warn_days` resolver, and the `athenaeum status` surfacing.
"""

from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from athenaeum import drain, drain_advisor, spend
from athenaeum.cli import main
from athenaeum.models import TokenUsage
from athenaeum.run_settings import resolve_drain_warn_days
from tests.environ_support import changed_names, child_environ

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _restore_environ() -> None:
    """Snapshot/restore os.environ — run_drain mutates it directly (per-window
    ceiling + forced provider).

    Belt and braces since issue athenaeum#2421: ``run_drain`` now restores both
    writes itself, so this fixture no longer carries the isolation (an
    unguarded caller elsewhere in the suite was the leak, and the fix had to be
    at the source). Kept because the tests below assert on the env directly."""
    saved = child_environ(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def _ledger_record(
    *,
    files_processed: int | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    api_calls: int = 0,
    provider: str = "anthropic",
    run_type: str = "librarian",
    estimated_cost_usd: float = 0.0,
    ts: datetime | None = None,
) -> dict:
    rec = {
        "v": 1,
        "ts": (ts or datetime(2026, 7, 1, tzinfo=timezone.utc))
        .isoformat()
        .replace("+00:00", "Z"),
        "run_type": run_type,
        "provider": provider,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "api_calls": api_calls,
        "estimated_cost_usd": estimated_cost_usd,
    }
    if files_processed is not None:
        rec["files_processed"] = files_processed
    return rec


def _write_ledger(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Estimators — rate from ledger / fallback / none
# ---------------------------------------------------------------------------


class TestEstimateFilesPerNight:
    def test_rate_from_ledger(self) -> None:
        records = [
            _ledger_record(files_processed=10),
            _ledger_record(files_processed=20),
            _ledger_record(files_processed=30),
        ]
        rate, source = drain_advisor.estimate_files_per_night(records)
        assert source == "ledger"
        assert rate == 20.0  # (10 + 20 + 30) / 3

    def test_ignores_non_librarian_and_missing_files(self) -> None:
        records = [
            _ledger_record(files_processed=10),
            _ledger_record(files_processed=99, run_type="answers"),  # wrong type
            _ledger_record(input_tokens=5),  # no files_processed (pre-athenaeum#470)
            _ledger_record(files_processed=0),  # zero — not usable
        ]
        rate, source = drain_advisor.estimate_files_per_night(records)
        assert source == "ledger"
        assert rate == 10.0

    def test_nightly_run_type_still_counts_toward_the_rate(self) -> None:
        """athenaeum#1136 BLOCKING TRAP regression: a scheduled nightly now tags
        its ledger rows ``run_type="librarian-nightly"`` (distinct from the
        plain ``"librarian"`` an interactive/session run keeps using, so
        ``athenaeum spend --by-provider`` can attribute burn to it
        separately). An exact ``run_type != "librarian"`` filter here would
        have silently dropped every nightly row from this rate the moment
        that landed — degrading drain advice with no error. Family-matching
        (``spend.is_librarian_run_type``) must keep counting it."""
        records = [
            _ledger_record(files_processed=10, run_type="librarian"),
            _ledger_record(files_processed=30, run_type="librarian-nightly"),
            _ledger_record(files_processed=99, run_type="answers"),  # still excluded
        ]
        rate, source = drain_advisor.estimate_files_per_night(records)
        assert source == "ledger"
        assert rate == 20.0  # (10 + 30) / 2 -- the nightly row counted

    def test_fallback_to_this_run(self) -> None:
        rate, source = drain_advisor.estimate_files_per_night([], this_run_files=7)
        assert source == "this-run"
        assert rate == 7.0

    def test_none_when_no_history_and_no_this_run(self) -> None:
        rate, source = drain_advisor.estimate_files_per_night([], this_run_files=0)
        assert source == "none"
        assert rate == 0.0

    def test_respects_max_history_window(self) -> None:
        records = [_ledger_record(files_processed=100)] + [
            _ledger_record(files_processed=10) for _ in range(3)
        ]
        rate, source = drain_advisor.estimate_files_per_night(records, max_history=3)
        assert source == "ledger"
        assert rate == 10.0  # oldest (100) excluded by the window


class TestEstimateEtaNights:
    def test_basic(self) -> None:
        assert drain_advisor.estimate_eta_nights(202, 11) == 19  # ceil(202/11)

    def test_empty_backlog_is_zero(self) -> None:
        assert drain_advisor.estimate_eta_nights(0, 11) == 0

    def test_unknown_rate_is_inf(self) -> None:
        assert drain_advisor.estimate_eta_nights(50, 0) == math.inf


class TestObservedTokensPerFile:
    def test_averages_over_history(self) -> None:
        records = [
            _ledger_record(files_processed=2, input_tokens=100, output_tokens=10),
            _ledger_record(files_processed=3, input_tokens=200, output_tokens=20),
        ]
        avg_in, avg_out = drain_advisor.observed_tokens_per_file(records)
        assert avg_in == 60.0  # 300 tokens / 5 files
        assert avg_out == 6.0  # 30 tokens / 5 files

    def test_none_when_no_history(self) -> None:
        assert drain_advisor.observed_tokens_per_file([]) is None


class TestObservedCallsPerFile:
    """Issue athenaeum#713: sibling to :class:`TestObservedTokensPerFile`, same
    ``_librarian_records_with_files`` history window and ``None`` contract,
    but for API-call count rather than tokens — the calls/file figure the
    backlog price sheet and ordinary-night table both need."""

    def test_averages_over_history(self) -> None:
        records = [
            _ledger_record(files_processed=2, api_calls=20),
            _ledger_record(files_processed=3, api_calls=30),
        ]
        calls = drain_advisor.observed_calls_per_file(records)
        assert calls == 10.0  # 50 calls / 5 files

    def test_none_when_no_history(self) -> None:
        assert drain_advisor.observed_calls_per_file([]) is None

    def test_ignores_non_librarian_and_zero_files_records(self) -> None:
        records = [
            _ledger_record(files_processed=2, api_calls=20),
            _ledger_record(run_type="answers", files_processed=100, api_calls=999),
            _ledger_record(files_processed=0, api_calls=999),
        ]
        assert drain_advisor.observed_calls_per_file(records) == 10.0

    def test_respects_max_history_window(self) -> None:
        records = [
            _ledger_record(files_processed=1, api_calls=100),  # excluded by window
            _ledger_record(files_processed=1, api_calls=10),
            _ledger_record(files_processed=1, api_calls=10),
        ]
        assert drain_advisor.observed_calls_per_file(records, max_history=2) == 10.0


class TestEstimateDrainCostUsd:
    def test_price_table_with_batch_discount(self) -> None:
        # sonnet-4 rates: $3/MTok in, $15/MTok out.
        full = drain_advisor.estimate_drain_cost_usd(
            backlog=1,
            avg_input_per_file=1_000_000,
            avg_output_per_file=1_000_000,
            model="claude-sonnet-4",
            batch=False,
        )
        assert full == pytest.approx(18.0)  # 3 + 15
        batched = drain_advisor.estimate_drain_cost_usd(
            backlog=1,
            avg_input_per_file=1_000_000,
            avg_output_per_file=1_000_000,
            model="claude-sonnet-4",
            batch=True,
        )
        assert batched == pytest.approx(9.0)  # half of 18

    def test_unknown_model_uses_blended_rate(self) -> None:
        cost = drain_advisor.estimate_drain_cost_usd(
            backlog=1,
            avg_input_per_file=1_000_000,
            avg_output_per_file=1_000_000,
            model="some-proxy-model",
            batch=False,
        )
        assert cost == pytest.approx(9.0)  # blended 1.5 in + 7.5 out

    def test_scales_with_backlog(self) -> None:
        cost = drain_advisor.estimate_drain_cost_usd(
            backlog=100,
            avg_input_per_file=1000,
            avg_output_per_file=100,
            model="claude-haiku-4",  # $1/MTok in, $5/MTok out
            batch=True,
        )
        # per file = (1000*1 + 100*5)/1e6 = 0.0015 ; *100 = 0.15 ; *0.5 = 0.075
        assert cost == pytest.approx(0.075)


class TestEstimateModelResolution:
    """Issue athenaeum#571 (M18): the drain estimate prices at the resolved ``models.write``
    model, not a hardcoded literal — env > yaml > ``DEFAULT_WRITE_MODEL``."""

    def test_default_is_the_write_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_WRITE_MODEL", raising=False)
        assert drain_advisor._resolve_estimate_model(None) == drain_advisor.DEFAULT_WRITE_MODEL

    def test_env_override_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_WRITE_MODEL", "claude-opus-4-8")
        assert drain_advisor._resolve_estimate_model(None) == "claude-opus-4-8"
        assert (
            drain_advisor._resolve_estimate_model({"models": {"write": "claude-haiku-4"}})
            == "claude-opus-4-8"  # env beats yaml
        )

    def test_yaml_models_write_used_when_env_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_WRITE_MODEL", raising=False)
        assert (
            drain_advisor._resolve_estimate_model({"models": {"write": "claude-opus-4-8"}})
            == "claude-opus-4-8"
        )

    def test_cost_follows_write_model_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The audit's exact failure: override models.write to Opus and the
        # estimate must price at Opus rates (5/25), not a stale Sonnet default
        # (3/15). Same tokens, batch off — Opus estimate must exceed Sonnet.
        monkeypatch.delenv("ATHENAEUM_WRITE_MODEL", raising=False)
        kw = dict(
            backlog=100,
            avg_input_per_file=20_000,
            avg_output_per_file=1_500,
            batch=False,
        )
        opus = drain_advisor.estimate_drain_cost_usd(
            config={"models": {"write": "claude-opus-4-8"}}, **kw
        )
        sonnet = drain_advisor.estimate_drain_cost_usd(
            config={"models": {"write": "claude-sonnet-4"}}, **kw
        )
        assert opus > sonnet


class TestRoundUpBudget:
    @pytest.mark.parametrize(
        "value,expected",
        [(0.3, 0.5), (0.6, 1.0), (1.2, 2.0), (3.0, 5.0), (7.0, 10.0), (12.0, 20.0)],
    )
    def test_nice_rounding(self, value: float, expected: float) -> None:
        assert drain_advisor._round_up_budget(value) == expected

    def test_zero(self) -> None:
        assert drain_advisor._round_up_budget(0) == 0.0


# ---------------------------------------------------------------------------
# Advisor — threshold logic + command
# ---------------------------------------------------------------------------


class TestBuildAdvisory:
    def test_empty_backlog_is_silent(self) -> None:
        assert (
            drain_advisor.build_advisory(backlog=0, ledger_records=[], warn_days=3) is None
        )

    def test_below_threshold_is_silent(self) -> None:
        records = [_ledger_record(files_processed=50)]  # 50/night
        # backlog 100 -> 2 nights, threshold 3 -> silent.
        assert (
            drain_advisor.build_advisory(backlog=100, ledger_records=records, warn_days=3)
            is None
        )

    def test_above_threshold_warns_with_command(self) -> None:
        records = [
            _ledger_record(files_processed=10, input_tokens=20_000, output_tokens=1_500)
        ]
        adv = drain_advisor.build_advisory(backlog=200, ledger_records=records, warn_days=3)
        assert adv is not None
        assert adv.eta_nights == 20  # ceil(200/10)
        assert adv.rate_source == "ledger"
        assert adv.line.startswith(drain_advisor.DRAIN_ADVISOR_PREFIX + ":")
        assert "athenaeum drain --max-usd" in adv.command
        assert "200 deferred file(s)" in adv.summary
        assert adv.suggested_max_usd > 0

    def test_unknown_rate_still_warns(self) -> None:
        adv = drain_advisor.build_advisory(
            backlog=42, ledger_records=[], warn_days=3, this_run_files=0
        )
        assert adv is not None
        assert adv.eta_nights == math.inf
        assert adv.rate_source == "none"
        assert "unknown number of nights" in adv.summary


# ---------------------------------------------------------------------------
# Drain pre-flight guards
# ---------------------------------------------------------------------------


class TestGuards:
    def test_check_api_key_missing(self) -> None:
        assert drain.check_api_key(env={}) is not None
        assert "ANTHROPIC_API_KEY" in drain.check_api_key(env={})

    def test_check_api_key_present(self) -> None:
        assert drain.check_api_key(env={"ANTHROPIC_API_KEY": "sk-x"}) is None

    def test_check_batch_deadline_finite_refused(self) -> None:
        err = drain.check_batch_deadline(max_runtime=300)
        assert err is not None and "finite run deadline" in err

    def test_check_batch_deadline_unbounded_ok(self) -> None:
        assert drain.check_batch_deadline(max_runtime=0) is None
        assert drain.check_batch_deadline(max_runtime=-1) is None

    def test_resolve_drain_runtime_default_unbounded(self) -> None:
        assert drain.resolve_drain_runtime(None, env={}) == 0

    def test_resolve_drain_runtime_env_wins(self) -> None:
        assert (
            drain.resolve_drain_runtime(
                {"librarian": {"max_runtime": 999}}, env={"ATHENAEUM_MAX_RUNTIME": "300"}
            )
            == 300
        )

    def test_resolve_drain_runtime_yaml(self) -> None:
        assert (
            drain.resolve_drain_runtime({"librarian": {"max_runtime": 120}}, env={})
            == 120
        )


# ---------------------------------------------------------------------------
# drain_spend_usd + run_drain loop (injected fakes)
# ---------------------------------------------------------------------------


class TestDrainSpendUsd:
    def test_sums_api_dollars_since(self, tmp_path: Path) -> None:
        ledger = tmp_path / "spend.jsonl"
        start = datetime(2026, 7, 10, tzinfo=timezone.utc)
        _write_ledger(
            ledger,
            [
                _ledger_record(
                    estimated_cost_usd=2.0, ts=start - timedelta(hours=1)
                ),  # before drain start — excluded
                _ledger_record(
                    estimated_cost_usd=3.0, ts=start + timedelta(minutes=5)
                ),
                _ledger_record(
                    estimated_cost_usd=99.0,
                    provider="claude-cli",
                    ts=start + timedelta(minutes=6),
                ),  # subscription — $0
                _ledger_record(
                    estimated_cost_usd=1.5, ts=start + timedelta(minutes=7)
                ),
            ],
        )
        assert drain.drain_spend_usd(ledger, since=start) == pytest.approx(4.5)


class TestRunDrainLoop:
    @pytest.fixture(autouse=True)
    def _opener(self, open_test_store) -> None:
        self._open_store = open_test_store

    def _harness(self, tmp_path: Path, backlog_start: int, per_window):
        """Return (kwargs, calls) for run_drain with a scripted fake run_fn.

        per_window: list of (files_drained, cost_usd) applied per window.
        """
        ledger = tmp_path / "spend.jsonl"
        backlog = [backlog_start]
        start = datetime(2026, 7, 10, tzinfo=timezone.utc)
        calls = {"n": 0}

        def fake_run(*args: object, **_kwargs):
            i = calls["n"]
            calls["n"] += 1
            drained, cost = per_window[i] if i < len(per_window) else (0, 0.0)
            backlog[0] = max(0, backlog[0] - drained)
            if cost:
                with open(ledger, "a", encoding="utf-8") as fh:
                    fh.write(
                        json.dumps(
                            _ledger_record(
                                estimated_cost_usd=cost,
                                ts=start + timedelta(minutes=i + 1),
                            )
                        )
                        + "\n"
                    )
            return 0

        # The spend ledger sits in tmp_path, so the store opens over a folder beside it.
        ks = self._open_store(tmp_path / "knowledge")
        kwargs = dict(
            store=ks,
            max_files=50,
            ledger_path=ledger,
            run_fn=fake_run,
            backlog_fn=lambda _root: backlog[0],
            now=start,
        )
        return kwargs, calls, backlog

    def test_run_fn_gets_the_store_and_the_surface_wiki_location(
        self, tmp_path: Path
    ) -> None:
        # athenaeum#3919: ``run`` takes one store; a surface (a non-default wiki)
        # must reach ``run_fn`` as its location or it is lost.
        kwargs, _calls, backlog = self._harness(tmp_path, 1, [(1, 0.1)])
        ks = kwargs["store"]
        surface_dir = tmp_path / "surface"

        class _Surfaced:
            def directory(
                self, namespace: str | None = None, *, location: str | None = None
            ) -> Path:
                if namespace == "wiki":
                    assert location == "surface"
                    return surface_dir
                return ks.directory(namespace)

        surfaced = _Surfaced()

        seen: dict[str, object] = {}

        def run_fn(*args: object, **kw: object) -> int:
            seen.update(kw, args=args)
            backlog[0] = 0
            return 0

        kwargs.update(run_fn=run_fn, store=surfaced, wiki_location="surface")
        assert drain.run_drain(max_usd=10.0, **kwargs) == 0
        assert seen["args"] == (surfaced,)
        assert seen["raw_location"] is None
        assert seen["wiki_location"] == "surface"

    def test_heartbeat_is_threaded_into_every_window(self, tmp_path: Path) -> None:
        # Issue athenaeum#1230: the drain loop forces max_runtime=0 (unbounded —
        # batch mode block-polls the Anthropic Batch API) and the CLI wrapper
        # holds ONE run lock across the whole multi-window drain, so it must
        # heartbeat like every other long-running holder. Verify the
        # `heartbeat` callable passed into `run_drain` reaches `run_fn` on
        # EVERY window, not just wired-but-unused.
        received: list[object] = []
        backlog = [20]

        def fake_run(*args: object, **kwargs):
            received.append(kwargs.get("heartbeat"))
            backlog[0] = 0  # this window drains the whole (fake) backlog
            return 0

        ledger = tmp_path / "spend.jsonl"
        start = datetime(2026, 7, 10, tzinfo=timezone.utc)

        def sentinel_heartbeat() -> None:
            pass

        ks = self._open_store(tmp_path / "knowledge")
        rc = drain.run_drain(
            store=ks,
            max_usd=10.0,
            max_files=50,
            ledger_path=ledger,
            run_fn=fake_run,
            backlog_fn=lambda _root: backlog[0],
            now=start,
            heartbeat=sentinel_heartbeat,
        )
        assert rc == 0
        assert received == [sentinel_heartbeat]

    def test_empty_backlog_returns_immediately(self, tmp_path: Path) -> None:
        kwargs, calls, _ = self._harness(tmp_path, 0, [])
        assert drain.run_drain(max_usd=10.0, **kwargs) == 0
        assert calls["n"] == 0  # never ran a window

    def test_drains_to_empty(self, tmp_path: Path) -> None:
        kwargs, calls, backlog = self._harness(
            tmp_path, 100, [(50, 0.0), (50, 0.0)]
        )
        assert drain.run_drain(max_usd=10.0, **kwargs) == 0
        assert calls["n"] == 2
        assert backlog[0] == 0

    def test_cumulative_ceiling_stops(self, tmp_path: Path) -> None:
        # Each window drains 10 files at $6; ceiling $10 trips after window 2.
        kwargs, calls, backlog = self._harness(
            tmp_path, 100, [(10, 6.0), (10, 6.0), (10, 6.0)]
        )
        assert drain.run_drain(max_usd=10.0, **kwargs) == 0
        assert calls["n"] == 2  # stopped once cumulative $12 >= $10
        assert backlog[0] == 80  # not fully drained

    def test_zero_progress_stops_loudly(self, tmp_path: Path) -> None:
        kwargs, calls, backlog = self._harness(tmp_path, 100, [(0, 0.0)])
        assert drain.run_drain(max_usd=10.0, **kwargs) == 1  # loud nonzero
        assert calls["n"] == 1

    def test_forces_provider_api(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Issue athenaeum#3379: the forcing reaches every window as an argument
        # to the run, and the environment is never written (so an entry value
        # of `claude-cli` is simply still there).
        monkeypatch.setenv(drain.PROVIDER_ENV, "claude-cli")
        kwargs, _calls, _ = self._harness(tmp_path, 100, [(50, 0.0), (50, 0.0)])
        seen: list[object] = []
        scripted = kwargs["run_fn"]

        def recording_run(*args: object, **call_kwargs):
            seen.append(call_kwargs.get("provider_override"))
            return scripted(**call_kwargs)

        kwargs["run_fn"] = recording_run
        assert drain.run_drain(max_usd=10.0, **kwargs) == 0
        assert seen == ["api", "api"]  # every window, not just the first
        assert os.environ[drain.PROVIDER_ENV] == "claude-cli"

    def test_an_absent_provider_env_stays_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(drain.PROVIDER_ENV, raising=False)
        kwargs, _calls, _ = self._harness(tmp_path, 50, [(50, 0.0)])
        assert drain.run_drain(max_usd=10.0, **kwargs) == 0
        exported = drain.PROVIDER_ENV in os.environ
        assert not exported

    @pytest.mark.parametrize("scenario", ["done", "zero-progress", "raises"])
    def test_environment_is_unchanged_after_a_drain(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
    ) -> None:
        # Issue athenaeum#3379: a whole-environment snapshot, on the success
        # path and both error paths (a loud zero-progress return and a raising
        # window), and INSIDE each window too -- not merely after the call.
        monkeypatch.setenv(drain.PROVIDER_ENV, "claude-cli")
        monkeypatch.setenv(drain.SPEND_CEILING_ENV, "1.000000")
        per_window = [(0, 0.0)] if scenario == "zero-progress" else [(50, 0.0)]
        kwargs, _calls, _ = self._harness(tmp_path, 100 if scenario != "done" else 50, per_window)
        scripted = kwargs["run_fn"]
        before = child_environ(os.environ)
        inside: list[list[str]] = []  # names that differ, per window

        def recording_run(*args: object, **call_kwargs):
            inside.append(changed_names(before, os.environ))
            if scenario == "raises":
                raise RuntimeError("window blew up")
            return scripted(**call_kwargs)

        kwargs["run_fn"] = recording_run
        if scenario == "raises":
            with pytest.raises(RuntimeError, match="window blew up"):
                drain.run_drain(max_usd=10.0, **kwargs)
        else:
            drain.run_drain(max_usd=10.0, **kwargs)
        assert inside and not any(inside)
        changed = changed_names(before, os.environ)
        assert changed == []

    def test_per_window_spend_ceiling_is_passed_not_exported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The drain's remaining budget rides on the call and beats an
        # operator's own value; the variable itself is untouched.
        monkeypatch.setenv(drain.SPEND_CEILING_ENV, "1.000000")
        kwargs, _calls, _ = self._harness(tmp_path, 50, [(50, 0.0)])
        scripted = kwargs["run_fn"]
        seen: list[tuple[object, object]] = []

        def recording_run(*args: object, **call_kwargs):
            seen.append(
                (
                    call_kwargs.get("spend_max_usd_per_run_override"),
                    call_kwargs.get("spend_drain_budget"),
                )
            )
            return scripted(**call_kwargs)

        kwargs["run_fn"] = recording_run
        assert drain.run_drain(max_usd=10.0, **kwargs) == 0
        assert seen == [(10.0, True)]  # the drain's remaining budget, not the $1
        assert os.environ[drain.SPEND_CEILING_ENV] == "1.000000"

    def test_drain_source_has_no_environment_writes(self) -> None:
        # Issue athenaeum#3379 acceptance: no assignment to os.environ in drain.py.
        import ast

        tree = ast.parse(Path(drain.__file__).read_text(encoding="utf-8"))
        offenders: list[int] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)):
                targets = node.targets if not isinstance(node, ast.AugAssign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Subscript) and "environ" in ast.dump(t.value):
                        offenders.append(node.lineno)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"update", "setdefault", "pop", "popitem", "clear"}
                and "environ" in ast.dump(node.func.value)
            ):
                offenders.append(node.lineno)
        assert offenders == []

    def test_aborts_when_ledger_unwritable(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Issue athenaeum#568 (H1): the cumulative dollar ceiling is only trustworthy if
        # the ledger it re-reads can be written. An unwritable ledger must abort
        # the drain (return 1, run zero windows) rather than spend blind — a
        # blind drain spends up to max_usd PER WINDOW with no cumulative bound.
        kwargs, calls, backlog = self._harness(tmp_path, 100, [(50, 6.0)])
        # Make the ledger path unwritable: its parent is an existing FILE, so
        # mkdir(parents=True) / open both fail with a NotADirectoryError.
        not_a_dir = tmp_path / "blocker"
        not_a_dir.write_text("x", encoding="utf-8")
        kwargs["ledger_path"] = not_a_dir / "nested" / "spend.jsonl"
        with caplog.at_level(logging.ERROR, logger="athenaeum"):
            rc = drain.run_drain(max_usd=10.0, **kwargs)
        assert rc == 1
        assert calls["n"] == 0  # never spent a cent
        assert any(
            "spend ledger" in r.getMessage() and "not writable" in r.getMessage().lower()
            for r in caplog.records
        )

    def test_writable_ledger_probe_does_not_disturb_normal_run(
        self, tmp_path: Path
    ) -> None:
        # The writability probe must be transparent to a healthy drain: creating
        # an empty ledger file up front is harmless and the loop proceeds.
        kwargs, calls, backlog = self._harness(tmp_path, 100, [(50, 0.0), (50, 0.0)])
        assert drain.run_drain(max_usd=10.0, **kwargs) == 0
        assert calls["n"] == 2
        assert backlog[0] == 0


# ---------------------------------------------------------------------------
# Config resolver
# ---------------------------------------------------------------------------


class TestResolveDrainWarnDays:
    def test_default(self) -> None:
        assert resolve_drain_warn_days(None) == 3
        assert resolve_drain_warn_days({}) == 3
        assert resolve_drain_warn_days({"librarian": {}}) == 3

    def test_yaml_value(self) -> None:
        assert resolve_drain_warn_days({"librarian": {"drain_warn_days": 7}}) == 7

    def test_rejects_bool_and_nonpositive(self) -> None:
        assert resolve_drain_warn_days({"librarian": {"drain_warn_days": True}}) == 3
        assert resolve_drain_warn_days({"librarian": {"drain_warn_days": 0}}) == 3
        assert resolve_drain_warn_days({"librarian": {"drain_warn_days": -1}}) == 3


class TestTemplateAdvertisesDrainKey:
    def test_template_documents_drain_warn_days(self) -> None:
        from athenaeum.init import _DEFAULT_CONFIG_CONTENT

        assert "#   drain_warn_days: 3" in _DEFAULT_CONFIG_CONTENT


# ---------------------------------------------------------------------------
# Ledger files_processed roundtrip (throughput plumbing)
# ---------------------------------------------------------------------------


class TestLedgerFilesProcessed:
    def test_build_record_includes_files_processed(self) -> None:
        u = TokenUsage()
        u.add(100, 50, model="claude-sonnet-4")
        rec = spend.build_record(
            u, run_type="librarian", provider="api", files_processed=7
        )
        assert rec["files_processed"] == 7

    def test_build_record_omits_when_not_given(self) -> None:
        u = TokenUsage()
        u.add(100, 50, model="claude-sonnet-4")
        rec = spend.build_record(u, run_type="answers", provider="api")
        assert "files_processed" not in rec

    def test_record_spend_roundtrip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = tmp_path / "spend.jsonl"
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(ledger))
        monkeypatch.delenv("ATHENAEUM_SPEND_LEDGER_ENABLED", raising=False)
        u = TokenUsage()
        u.add(1000, 200, model="claude-sonnet-4")
        assert spend.record_spend(
            u, run_type="librarian", provider="api", files_processed=12
        )
        records = spend.read_ledger(ledger)
        assert records[-1]["files_processed"] == 12


# ---------------------------------------------------------------------------
# CLI — pre-flight refusals + empty backlog (never runs a real drain)
# ---------------------------------------------------------------------------


def _seed_knowledge(tmp_path: Path, *, raw_files: int, in_place: bool = False) -> Path:
    """Seed a knowledge root: ``tmp_path/knowledge``, or ``tmp_path`` itself when *in_place*
    (the ``store`` fixture's root)."""
    kr = tmp_path if in_place else tmp_path / "knowledge"
    (kr / "wiki").mkdir(parents=True, exist_ok=True)
    src = kr / "raw" / "test"
    src.mkdir(parents=True, exist_ok=True)
    for i in range(raw_files):
        (src / f"2026010{i % 9 + 1}T000000Z-abcd12{i:02d}.md").write_text(
            "raw note", encoding="utf-8"
        )
    return kr


class TestDrainCli:
    def test_missing_api_key_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        kr = _seed_knowledge(tmp_path, raw_files=2)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        rc = main(["drain", "--max-usd", "5", "--path", str(kr)])
        assert rc == 1
        assert "ANTHROPIC_API_KEY" in capsys.readouterr().err

    def test_batch_finite_deadline_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        kr = _seed_knowledge(tmp_path, raw_files=2)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
        monkeypatch.setenv("ATHENAEUM_MAX_RUNTIME", "300")
        rc = main(["drain", "--max-usd", "5", "--path", str(kr)])
        assert rc == 1
        assert "finite run deadline" in capsys.readouterr().err

    def test_missing_yes_non_interactive_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        kr = _seed_knowledge(tmp_path, raw_files=2)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
        monkeypatch.delenv("ATHENAEUM_MAX_RUNTIME", raising=False)
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(tmp_path / "spend.jsonl"))
        # pytest's captured stdin is not a TTY, so no --yes must refuse.
        rc = main(["drain", "--max-usd", "5", "--path", str(kr)])
        assert rc == 1
        assert "--yes" in capsys.readouterr().err

    def test_empty_backlog_noop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        kr = _seed_knowledge(tmp_path, raw_files=0)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
        monkeypatch.delenv("ATHENAEUM_MAX_RUNTIME", raising=False)
        rc = main(["drain", "--max-usd", "5", "--yes", "--path", str(kr)])
        assert rc == 0
        assert "empty" in capsys.readouterr().out.lower()

    def test_requires_max_usd(self, tmp_path: Path) -> None:
        kr = _seed_knowledge(tmp_path, raw_files=1)
        with pytest.raises(SystemExit) as exc:
            main(["drain", "--path", str(kr)])
        assert exc.value.code == 2  # argparse: required flag missing

    def test_success_path_acquires_lock_and_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        kr = _seed_knowledge(tmp_path, raw_files=3)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
        monkeypatch.delenv("ATHENAEUM_MAX_RUNTIME", raising=False)
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(tmp_path / "spend.jsonl"))
        called = {}

        def fake_run_drain(**kwargs):
            called.update(kwargs)
            return 0

        monkeypatch.setattr(drain, "run_drain", fake_run_drain)
        rc = main(["drain", "--max-usd", "50", "--yes", "--path", str(kr)])
        assert rc == 0
        assert called["max_usd"] == 50.0
        out = capsys.readouterr().out
        assert "estimated cost" in out

    def test_estimate_exceeds_ceiling_note(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        kr = _seed_knowledge(tmp_path, raw_files=50)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
        monkeypatch.delenv("ATHENAEUM_MAX_RUNTIME", raising=False)
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(tmp_path / "spend.jsonl"))
        monkeypatch.setattr(drain, "run_drain", lambda **kwargs: 0)
        # A tiny ceiling below the coarse-default estimate for 50 files.
        rc = main(["drain", "--max-usd", "0.001", "--yes", "--path", str(kr)])
        assert rc == 0
        assert "exceeds the ceiling" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# status surfacing
# ---------------------------------------------------------------------------


class TestStatusSurfacing:
    def test_status_surfaces_advisory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store, tmp_path_factory
    ) -> None:
        from athenaeum.status import format_status, status

        _seed_knowledge(tmp_path, raw_files=100, in_place=True)
        # outside the store: a ledger inside a store root is refused
        ledger = tmp_path_factory.mktemp("ledger") / "spend.jsonl"
        _write_ledger(ledger, [_ledger_record(files_processed=5)])  # slow: 5/night
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(ledger))
        info = status(store)
        assert info["drain_advisory"] is not None
        assert "athenaeum drain" in info["drain_advisory"]
        assert "Backlog drain:" in format_status(info)

    def test_status_silent_below_threshold(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store, tmp_path_factory
    ) -> None:
        from athenaeum.status import format_status, status

        _seed_knowledge(tmp_path, raw_files=2, in_place=True)
        # outside the store: a ledger inside a store root is refused
        ledger = tmp_path_factory.mktemp("ledger") / "spend.jsonl"
        _write_ledger(ledger, [_ledger_record(files_processed=50)])  # fast
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(ledger))
        info = status(store)
        assert info["drain_advisory"] is None
        assert "Backlog drain:" not in format_status(info)


class TestLedgerWritableProbe:
    def test_a_ledger_inside_a_store_is_refused_not_reported_unwritable(
        self, tmp_path: Path
    ) -> None:
        from athenaeum.storage import local

        store = tmp_path / "store"
        store.mkdir()
        local._reset_store_locations()
        local.register_store_location(store)
        try:
            with pytest.raises(local.LocalRefusal):
                drain._ledger_writable(store / "spend.jsonl")
        finally:
            local._reset_store_locations()
        assert not (store / "spend.jsonl").exists()

    def test_the_probe_creates_the_parents_and_an_empty_ledger(self, tmp_path: Path) -> None:
        ledger = tmp_path / "a" / "b" / "spend.jsonl"
        assert drain._ledger_writable(ledger) is True
        assert ledger.read_bytes() == b""
        assert drain._ledger_writable(ledger) is True
