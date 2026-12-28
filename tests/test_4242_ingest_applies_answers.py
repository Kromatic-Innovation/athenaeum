# SPDX-License-Identifier: Apache-2.0
"""``athenaeum ingest`` applies answered questions, and answers trigger it (athenaeum#4242)."""

from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from athenaeum import _cmd_index, _cmd_pending, answer_ingest, answers
from athenaeum.cli import main
from athenaeum.librarian import ANSWER_PASS_STAMP_NAME
from athenaeum.storage.runlock import RunLock
from tests.test_4242_answers_get_applied import (
    _archive,
    _note_block,
    _queue_text,
    _root,
    _snapshot,
)
from tests.test_ingest_answers_pass_4184 import CONFIG, _block, _pending

ANSWER = "The rockets one is current."


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    return tmp_path


@pytest.fixture
def passes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    real = _cmd_pending.run_answer_pass

    def counted(*args: object, **kwargs: object) -> object:
        calls.append(1)
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(_cmd_pending, "run_answer_pass", counted)
    return calls


def _ingest(root: Path, capsys: pytest.CaptureFixture[str], *flags: str) -> dict:
    capsys.readouterr()
    main(["ingest", "--path", str(root), *flags])
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_a_triggered_tick_applies_an_answer(
    home: Path, capsys: pytest.CaptureFixture[str], passes: list[int]
) -> None:
    root, wiki = _root(home)
    _ingest(root, capsys)  # stamps the intake, so nothing else is new
    _pending(wiki, [_block(1, {"uid": "p1"}, answer="reject")])

    summary = _ingest(root, capsys, "--if-triggered")

    assert summary["trigger"] == "answers"
    assert summary["answers"]["applied"] == 1
    assert "Apply correction 1" in _archive(wiki)


def test_an_unchanged_held_answer_does_not_fire_again(
    home: Path, capsys: pytest.CaptureFixture[str], passes: list[int]
) -> None:
    root, wiki = _root(home)
    _pending(wiki, [_block(1, {"uid": "p1"}, answer="perhaps")])
    first = _ingest(root, capsys, "--if-triggered")
    before = _snapshot(root)

    second = _ingest(root, capsys, "--if-triggered")

    assert first["answers"]["held"] == 1
    assert second["trigger"] != "answers"
    assert "answers" not in second
    assert passes == [1]
    assert _snapshot(root) == before


def test_a_changed_answer_fires_again(
    home: Path, capsys: pytest.CaptureFixture[str], passes: list[int]
) -> None:
    root, wiki = _root(home)
    path = _pending(wiki, [_block(1, {"uid": "p1"}, answer="perhaps")])
    _ingest(root, capsys, "--if-triggered")
    path.write_text(_queue_text(wiki).replace("perhaps", "reject"), encoding="utf-8")

    summary = _ingest(root, capsys, "--if-triggered")

    assert summary["trigger"] == "answers"
    assert summary["answers"]["applied"] == 1


def test_a_failing_pass_is_reported_and_does_not_fire_every_tick(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(home)
    _pending(wiki, [_note_block(ANSWER)])

    def broken(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("disk is gone")

    monkeypatch.setattr(_cmd_pending, "run_answer_pass", broken)
    first = _ingest(root, capsys, "--if-triggered")
    second = _ingest(root, capsys, "--if-triggered")

    assert first["answers"] == {"error": "RuntimeError: disk is gone"}
    assert second["trigger"] != "answers"


def test_the_deadline_leaves_the_rest_untouched_and_fires_again(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(home)
    _pending(wiki, [_block(1, {"uid": "p1"}), _block(2, {"uid": "p2"})])
    (root / "athenaeum.yaml").write_text(json.dumps(CONFIG), encoding="utf-8")

    # Time runs out as the pass begins. The first block is still dealt with.
    now = [0.0]
    monkeypatch.setattr(_cmd_index, "time", SimpleNamespace(monotonic=lambda: now[0]))
    real = _cmd_pending.run_answer_pass

    def late(*args: object, **kwargs: object) -> object:
        now[0] = 1e9
        return real(*args, **kwargs)

    monkeypatch.setattr(_cmd_pending, "run_answer_pass", late)
    first = _ingest(root, capsys, "--if-triggered")
    monkeypatch.setattr(_cmd_index, "time", time)
    monkeypatch.setattr(_cmd_pending, "run_answer_pass", real)
    second = _ingest(root, capsys, "--if-triggered")

    assert first["answers"]["stopped_at_deadline"] is True
    assert first["answers"]["applied"] == 1
    assert second["trigger"] == "answers"
    assert second["answers"]["applied"] == 1


def test_a_tick_with_nothing_new_reads_no_queue(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:

    root, wiki = _root(home)
    _pending(wiki, [_block(1, {"uid": "p1"}, answer="perhaps")])
    _ingest(root, capsys, "--if-triggered")

    def no_read(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("an unchanged queue was parsed")

    for module in (answers, answer_ingest):
        monkeypatch.setattr(module, "parse_pending_questions", no_read)

    assert _ingest(root, capsys, "--if-triggered")["trigger"] != "answers"


def test_a_dry_run_applies_nothing(
    home: Path, capsys: pytest.CaptureFixture[str], passes: list[int]
) -> None:
    root, wiki = _root(home)
    _pending(wiki, [_note_block(ANSWER)])

    _ingest(root, capsys, "--dry-run")

    assert passes == []


def _limit_reached(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Today's spend at the per-day limit; returns the ledger."""
    monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_DAY", "20")
    ledger = home / "spend.jsonl"
    monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(ledger))
    now = datetime.now(timezone.utc).isoformat()
    ledger.write_text(
        json.dumps({"ts": now, "provider": "anthropic", "estimated_cost_usd": 25}) + "\n"
    )
    return ledger


def test_at_a_spending_limit_a_tick_still_applies_what_needs_no_model(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    passes: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """athenaeum#3406 skipped the whole tick; only the paid work waits now."""
    import anthropic

    root, wiki = _root(home)
    _ingest(root, capsys)
    note = _note_block(ANSWER).replace("gone.md", "other.md")
    _pending(wiki, [_block(1, {"uid": "p1"}, answer="reject"), note])
    client = MagicMock()
    client.messages.create.side_effect = AssertionError("a paid call")
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_kw: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    ledger = _limit_reached(home, monkeypatch)

    first = _ingest(root, capsys, "--if-triggered")
    second = _ingest(root, capsys, "--if-triggered")

    assert first["trigger"] == "per-day-spend-limit"
    assert first["answers"]["applied"] == 1
    assert "Apply correction 1" in _archive(wiki)
    assert ANSWER in _queue_text(wiki)
    held = {"compile": True, "answered_questions": 1, "decision_files": 0}
    assert first["held_for_spend_limit"] == held
    assert second["held_for_spend_limit"] == held
    assert "answers" not in second  # nothing more can be done without a call
    assert passes == [1]
    client.messages.create.assert_not_called()

    ledger.write_text("")  # the next accounting day
    client.messages.create.side_effect = RuntimeError("no model in this test")
    third = _ingest(root, capsys, "--if-triggered")

    assert third["trigger"] == "answers"
    assert passes == [1, 1]
    assert client.messages.create.called  # the free-text answer got its model now
    assert ANSWER in _archive(wiki)


def test_a_held_file_is_not_new_again_after_a_pass_that_ran_out_of_time(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import decision_answers

    root, wiki = _root(home)
    answers_dir = root / "raw" / "answers"
    answers_dir.mkdir(parents=True, exist_ok=True)
    name = "20260101T000000Z-coordinate-0a1b2c3d.md"
    (answers_dir / name).write_text("x\n", encoding="utf-8")

    def held_and_stopped(*_args: object, **_kwargs: object) -> object:
        report = decision_answers.ApplyReport(stopped=True, spend_held=[name])
        return report, 0, answer_ingest.IngestAnswersReport()

    monkeypatch.setattr(_cmd_pending, "run_answer_pass", held_and_stopped)
    args = argparse.Namespace(path=root, cache_dir=home / "cache")
    with RunLock(root) as lock:
        _cmd_index._apply_answers(
            args, {}, lock=lock, every_time=False,
            deadline=None, files_deadline=None, hold_paid=True,
        )

    left = _cmd_index._answers_to_apply(root, home / "cache")
    assert not left.waiting
    assert left.spend_held == (set(), {name})


def test_a_later_pass_under_the_limit_still_knows_what_waits(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    passes: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, wiki = _root(home)
    _ingest(root, capsys)
    note = _note_block(ANSWER).replace("gone.md", "other.md")
    path = _pending(wiki, [note])
    _limit_reached(home, monkeypatch)
    _ingest(root, capsys, "--if-triggered")
    path.write_text(
        _queue_text(wiki) + "\n" + _block(2, {"uid": "p2"}, answer="reject"), encoding="utf-8"
    )

    summary = _ingest(root, capsys, "--if-triggered")

    assert passes == [1, 1]
    assert summary["answers"]["applied"] == 1
    assert summary["held_for_spend_limit"]["answered_questions"] == 1


def test_at_the_limit_a_held_lock_is_not_an_error(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(home)
    _ingest(root, capsys)
    _pending(wiki, [_block(1, {"uid": "p1"}, answer="reject")])
    _limit_reached(home, monkeypatch)
    monkeypatch.setattr(_cmd_index, "_acquire_or_exit", lambda *_a: 75)
    capsys.readouterr()

    code = main(["ingest", "--path", str(root), "--if-triggered"])

    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (code, summary["trigger"]) == (0, "per-day-spend-limit")
    assert "answers" not in summary


@pytest.mark.parametrize("damaged", [{"blocks": 5}, {"blocks": [["x"]], "files": "y"}, 7])
def test_a_damaged_note_of_what_waits_is_taken_for_none(
    home: Path, capsys: pytest.CaptureFixture[str], damaged: object
) -> None:
    root, wiki = _root(home)
    _pending(wiki, [_block(1, {"uid": "p1"}, answer="reject")])
    _ingest(root, capsys)
    stamp_path = home / "cache" / ANSWER_PASS_STAMP_NAME
    stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
    stamp_path.write_text(json.dumps({**stamp, "spend_held": damaged}), encoding="utf-8")

    summary = _ingest(root, capsys, "--if-triggered")

    assert "error" not in summary
    assert _cmd_index._answers_to_apply(root, home / "cache").spend_held == (set(), set())


def test_a_tick_at_the_limit_lists_the_answer_folder_once(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(home)
    _pending(wiki, [_block(1, {"uid": "p1"}, answer="reject")])
    _ingest(root, capsys)
    _limit_reached(home, monkeypatch)
    real = _cmd_index._answers_to_apply
    looks: list[int] = []

    def counted(*args: Path) -> object:
        looks.append(1)
        return real(*args)

    monkeypatch.setattr(_cmd_index, "_answers_to_apply", counted)
    # new intake, so that a trigger fires and nothing about the answers does
    (root / "raw" / "sessions" / "20260101T000000Z-aaaaaaaa.md").write_text("x\n")

    summary = _ingest(root, capsys, "--if-triggered")

    assert summary["trigger"] == "per-day-spend-limit"
    assert looks == [1]
