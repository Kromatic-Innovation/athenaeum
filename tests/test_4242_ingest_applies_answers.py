# SPDX-License-Identifier: Apache-2.0
"""``athenaeum ingest`` applies answered questions, and answers trigger it (athenaeum#4242)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from athenaeum import _cmd_pending
from athenaeum.cli import main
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
    from athenaeum import _cmd_index, _cmd_pending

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
    from athenaeum import answers

    root, wiki = _root(home)
    _pending(wiki, [_block(1, {"uid": "p1"}, answer="perhaps")])
    _ingest(root, capsys, "--if-triggered")

    def no_read(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("an unchanged queue was parsed")

    monkeypatch.setattr(answers, "parse_pending_questions", no_read)

    assert _ingest(root, capsys, "--if-triggered")["trigger"] != "answers"


def test_a_dry_run_applies_nothing(
    home: Path, capsys: pytest.CaptureFixture[str], passes: list[int]
) -> None:
    root, wiki = _root(home)
    _pending(wiki, [_note_block(ANSWER)])

    _ingest(root, capsys, "--dry-run")

    assert passes == []
