# SPDX-License-Identifier: Apache-2.0
"""Page recompile does not re-spend on every run (athenaeum#4159).

Two separate guards, tested separately: an attempt that returned no usable plan
is remembered, and a triggered tick runs the phase at most once per maintenance
interval. All model calls are faked.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import page_recompile_plan as planning
from athenaeum.librarian import _run_page_recompile_phase
from athenaeum.spend import RUN_TYPE_LIBRARIAN_TRIGGERED
from tests.test_page_recompile_apply import _BODY, _write_page
from tests.test_page_recompile_nightly import (
    _client_for,
    _phase_ctx,
    _run,
    _seed,
    _StubClient,
    _StubResponse,
    wiki,  # noqa: F401  (fixture)
)


class _Answers(_StubClient):
    """Answers one prompt with *text*, or raises when *text* is ``None``."""

    def __init__(self, system: str, text: str | None) -> None:
        super().__init__()
        real = self.messages.create

        def _create(**kwargs: Any) -> Any:
            if kwargs.get("system") != system:
                return real(**kwargs)
            self.calls.append(kwargs)
            if text is None:
                raise RuntimeError("provider is down")
            return _StubResponse(text)

        self.messages.create = _create  # type: ignore[method-assign]


def _plan_calls(client: _StubClient, system: str) -> int:
    return sum(1 for c in client.calls if c.get("system") == system)


@pytest.mark.parametrize(
    ("system", "text"),
    [
        (planning.PAGE_RECOMPILE_PLAN_SYSTEM, "not json"),
        (planning.PAGE_RECOMPILE_VERIFY_SYSTEM, json.dumps({"sentences": []})),
    ],
    ids=["plan", "verify"],
)
def test_an_unusable_answer_is_asked_for_a_bounded_number_of_times(
    wiki: Path, system: str, text: str  # noqa: F811
) -> None:
    _seed(wiki)
    client = _Answers(system, text)
    for _ in range(5):
        _run(wiki, client=client)
    assert _plan_calls(client, system) == planning.MAX_PLAN_ATTEMPTS

    before = client.call_count
    _run(wiki, client=client)
    assert client.call_count == before


@pytest.mark.parametrize(
    "system",
    [planning.PAGE_RECOMPILE_PLAN_SYSTEM, planning.PAGE_RECOMPILE_VERIFY_SYSTEM],
    ids=["plan", "verify"],
)
def test_an_outage_never_suppresses_a_page(
    wiki: Path, monkeypatch: pytest.MonkeyPatch, system: str  # noqa: F811
) -> None:
    monkeypatch.setattr(planning, "with_retry", lambda fn, **_k: fn())
    monkeypatch.setattr(planning, "TRANSPORT_BACKOFF_SECONDS", 0)
    _seed(wiki)
    client = _Answers(system, None)
    for _ in range(4):
        _run(wiki, client=client)
    assert _plan_calls(client, system) == 4


def test_a_changed_page_or_planner_is_planned_again(
    wiki: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    system = planning.PAGE_RECOMPILE_PLAN_SYSTEM
    _seed(wiki)
    client = _Answers(system, "not json")
    for _ in range(3):
        _run(wiki, client=client)

    monkeypatch.setattr(planning, "PLANNER_VERSION", "next")
    _run(wiki, client=client)
    assert _plan_calls(client, system) == planning.MAX_PLAN_ATTEMPTS + 1

    _write_page(wiki, uid="page0000", name="Acme 0", body=_BODY + "\nOne more line.\n")
    _run(wiki, client=client)
    assert _plan_calls(client, system) == planning.MAX_PLAN_ATTEMPTS + 2


def test_a_planner_crash_after_a_call_is_bounded(
    wiki: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    def _boom(*_a: Any, **_k: Any) -> Any:
        raise KeyError("odd payload")

    monkeypatch.setattr(planning, "validate_plan", _boom)
    _seed(wiki)
    client = _client_for(_BODY)
    for _ in range(5):
        _run(wiki, client=client)
    assert _plan_calls(client, planning.PAGE_RECOMPILE_PLAN_SYSTEM) == 2


def _ticks(
    tmp_path: Path, client: _StubClient, monkeypatch: pytest.MonkeyPatch, n: int, **ctx: Any
) -> list[dict[str, Any]]:
    """Run the phase *n* times, each a new run that records its profile."""
    monkeypatch.setattr("athenaeum.librarian.build_llm_client", lambda *_a, **_k: client)
    history: list[dict[str, Any]] = []
    entries = []
    monkeypatch.setattr(
        "athenaeum.librarian.read_run_summary_history", lambda *_a, **_k: history
    )
    for _ in range(n):
        run = _phase_ctx(tmp_path, **ctx.get("config", {}))
        run.run_type = ctx.get("run_type", RUN_TYPE_LIBRARIAN_TRIGGERED)
        run.scans_after_compile = True  # as `run()` sets it
        _run_page_recompile_phase(run)
        name, _secs, fields = run.run_profile[-1]
        entries.append(fields)
        history.append({"ts": _now(), "phases": {name: fields}})
    return entries


def _now() -> str:
    from athenaeum.clock import now_iso

    return now_iso()


def test_a_triggered_tick_runs_the_phase_once_per_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "knowledge" / "wiki").mkdir(parents=True)
    _seed(tmp_path / "knowledge" / "wiki", count=3)
    client = _client_for(_BODY)
    config = {"max_pages_per_run": 1}
    entries = _ticks(tmp_path, client, monkeypatch, 4, config=config)

    assert [e["reason"] for e in entries[1:]] == ["skipped-interval"] * 3
    assert _plan_calls(client, planning.PAGE_RECOMPILE_PLAN_SYSTEM) == 1


@pytest.mark.parametrize("stop", ["deadline", "failure"])
def test_a_pass_that_spent_before_stopping_still_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    from athenaeum import page_recompile_nightly as nightly

    (tmp_path / "knowledge" / "wiki").mkdir(parents=True)
    _seed(tmp_path / "knowledge" / "wiki", count=3)
    client = _client_for(_BODY)
    real = nightly.run_nightly_page_recompile

    def _stopped(*args: Any, **kwargs: Any) -> Any:
        summary = real(*args, **kwargs)
        if stop == "failure":
            raise RuntimeError("after spending")
        summary.reason = nightly.REASON_DEADLINE_TRIPPED
        return summary

    monkeypatch.setattr(nightly, "run_nightly_page_recompile", _stopped)
    entries = _ticks(
        tmp_path, client, monkeypatch, 3, config={"max_pages_per_run": 1}
    )

    assert [e["reason"] for e in entries[1:]] == ["skipped-interval"] * 2


def test_the_pass_survives_the_run_summary_ledger(tmp_path: Path) -> None:
    """The fields the phase records are read back by the gate, through the file."""
    from athenaeum.run_summary_log import (
        SCAN_SPENT_FIELD,
        SCAN_STORE_FIELD,
        last_phase_pass,
        read_run_summary_history,
        write_run_summary_record,
    )

    fields = {"reason": "ok", SCAN_SPENT_FIELD: 1, SCAN_STORE_FIELD: "abc"}
    write_run_summary_record([("page-recompile", 1.0, fields)], cache_dir=tmp_path)
    history = read_run_summary_history(cache_dir=tmp_path)
    assert last_phase_pass(history, "page-recompile", store="abc") is not None


def test_the_nightly_run_is_never_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "knowledge" / "wiki").mkdir(parents=True)
    _seed(tmp_path / "knowledge" / "wiki", count=3)
    client = _client_for(_BODY)
    config = {"max_pages_per_run": 1}
    _ticks(tmp_path, client, monkeypatch, 3, config=config, run_type="librarian")

    assert _plan_calls(client, planning.PAGE_RECOMPILE_PLAN_SYSTEM) == 3


def test_a_verify_outage_pays_for_the_plan_once(
    wiki: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(planning, "with_retry", lambda fn, **_k: fn())
    _seed(wiki)
    client = _Answers(planning.PAGE_RECOMPILE_VERIFY_SYSTEM, None)
    for _ in range(6):
        _run(wiki, client=client)
    assert _plan_calls(client, planning.PAGE_RECOMPILE_PLAN_SYSTEM) == 1
    assert _plan_calls(client, planning.PAGE_RECOMPILE_VERIFY_SYSTEM) == 1  # backing off

    monkeypatch.setattr(planning, "TRANSPORT_BACKOFF_SECONDS", 0)
    capped = [_run(wiki, client=client).verify_capped for _ in range(12)]
    assert _plan_calls(client, planning.PAGE_RECOMPILE_PLAN_SYSTEM) == 1
    verifies = _plan_calls(client, planning.PAGE_RECOMPILE_VERIFY_SYSTEM)
    assert verifies == planning.MAX_TRANSPORT_ATTEMPTS
    assert sum(capped) == 1  # reported once


def test_verify_answering_again_completes_the_recorded_plan(
    wiki: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(planning, "with_retry", lambda fn, **_k: fn())
    monkeypatch.setattr(planning, "TRANSPORT_BACKOFF_SECONDS", 0)
    _seed(wiki)
    _run(wiki, client=_Answers(planning.PAGE_RECOMPILE_VERIFY_SYSTEM, None))

    working = _client_for(_BODY)
    summary = _run(wiki, client=working)

    assert summary.planned == 1
    assert [c["system"] for c in working.calls] == [planning.PAGE_RECOMPILE_VERIFY_SYSTEM]


@pytest.mark.parametrize("why", ["outage", "no-budget"])
def test_a_pass_that_achieved_nothing_is_not_the_days_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    monkeypatch.setattr(planning, "with_retry", lambda fn, **_k: fn())
    (tmp_path / "knowledge" / "wiki").mkdir(parents=True)
    _seed(tmp_path / "knowledge" / "wiki", count=3)
    config: dict[str, Any] = {"max_pages_per_run": 1}
    client: _StubClient = _client_for(_BODY)
    if why == "outage":
        client = _Answers(planning.PAGE_RECOMPILE_PLAN_SYSTEM, None)
    else:
        config["max_input_chars_per_run"] = 1

    entries = _ticks(tmp_path, client, monkeypatch, 3, config=config)

    assert all(e["reason"] != "skipped-interval" for e in entries)


def test_a_record_from_before_the_planner_field_still_holds(wiki: Path) -> None:  # noqa: F811
    from athenaeum.page_recompile_plan import default_page_recompile_ledger_path
    from tests.test_page_recompile_nightly import _wiki_store

    _seed(wiki)
    client = _StubClient(plan={"groups": [], "summary": ""})
    _run(wiki, client=client)
    ledger = default_page_recompile_ledger_path(_wiki_store(wiki))
    rows = [json.loads(line) for line in ledger.read_text().splitlines() if line]
    for row in rows:
        row.pop("planner", None)
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
    before = client.call_count

    assert _run(wiki, client=client).skipped_invalid == 1
    assert client.call_count == before


def test_a_changed_page_alone_is_planned_again(wiki: Path) -> None:  # noqa: F811
    system = planning.PAGE_RECOMPILE_PLAN_SYSTEM
    _seed(wiki)
    client = _Answers(system, "not json")
    for _ in range(3):
        _run(wiki, client=client)
    _write_page(wiki, uid="page0000", name="Acme 0", body=_BODY + "\nOne more line.\n")
    _run(wiki, client=client)
    assert _plan_calls(client, system) == planning.MAX_PLAN_ATTEMPTS + 1
