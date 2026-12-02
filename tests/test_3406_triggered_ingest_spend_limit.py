"""``ingest --if-triggered`` at a reached per-day spending limit (athenaeum#3406).

A fired trigger used to take the run lock, run every phase, defer every file
and exit 3 on each tick until the accounting day rolled over. It now reports
``per-day-spend-limit`` and exits 0 without the lock or a model call.
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum import spend
from athenaeum.cli import main
from athenaeum.models import TokenUsage
from athenaeum.storage import runlock


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def knowledge(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    schema = root / "wiki" / "_schema"
    schema.mkdir(parents=True)
    (schema / "types.md").write_text("# Types\n\n| Type |\n|------|\n| person |\n")
    (schema / "tags.md").write_text("# Tags\n\n| Tag |\n|-----|\n| active |\n")
    (schema / "access-levels.md").write_text("# Access\n\n| Level |\n|-------|\n| internal |\n")
    sessions = root / "raw" / "sessions"
    sessions.mkdir(parents=True)
    for name in ("auto-memory", "claude-session", "remote-session"):
        (root / "raw" / name).mkdir()
    (sessions / "20240410T120000Z-aabbccdd.md").write_text(
        "---\nuid: p-0001\ntype: person\nname: Alice\ntags: [active]\naccess: internal\n"
        "---\n\nNotes about Alice.\n"
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cache"
    path.mkdir()
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(path))
    monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(path / "spend.jsonl"))
    monkeypatch.delenv("ATHENAEUM_DISABLED", raising=False)
    monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_DAY", "20")
    monkeypatch.delenv("ATHENAEUM_SPEND_MAX_USD_PER_RUN", raising=False)
    return path


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    import anthropic

    client = MagicMock()
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    return client


@pytest.fixture
def lock_acquires(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    acquired: list[int] = []
    original = runlock.RunLock.acquire

    def _spy(self: Any, *args: Any, **kwargs: Any) -> Any:
        acquired.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(runlock.RunLock, "acquire", _spy)
    return acquired


def _spend(cache: Path, usd: float, *, when: datetime | None = None) -> None:
    ts = (when or datetime.now(timezone.utc)).isoformat()
    with (cache / "spend.jsonl").open("a") as fh:
        fh.write(json.dumps({"ts": ts, "provider": "anthropic", "estimated_cost_usd": usd}) + "\n")


def _tick(
    knowledge: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any]]:
    rc = main(["ingest", "--if-triggered", "--path", str(knowledge), "--cache-dir", str(cache)])
    return rc, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_limit_reached_exits_0_without_lock_or_model(
    knowledge: Path,
    cache: Path,
    model: MagicMock,
    lock_acquires: list[int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _spend(cache, 25.0)

    rc, summary = _tick(knowledge, cache, capsys)

    assert rc == 0
    assert lock_acquires == []
    model.messages.create.assert_not_called()
    assert summary["noop"] is True
    assert summary["trigger"] == "per-day-spend-limit"
    assert "per-day API dollar ceiling reached" in summary["spend_limit"]
    assert (knowledge / "raw" / "sessions" / "20240410T120000Z-aabbccdd.md").exists()
    # A refused tick is not a completed run: the trigger clocks do not advance.
    assert not (cache / "reasoning-trigger-stamp.json").exists()


def test_second_tick_same_day_logs_nothing_at_warning(
    knowledge: Path,
    cache: Path,
    model: MagicMock,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _spend(cache, 25.0)
    with caplog.at_level(logging.INFO):
        _tick(knowledge, cache, capsys)
    first = [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and "spending limit" in r.getMessage()
    ]
    assert len(first) == 1

    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc, summary = _tick(knowledge, cache, capsys)
    assert rc == 0
    assert summary["trigger"] == "per-day-spend-limit"
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert [r for r in caplog.records if "spending limit" in r.getMessage()]


def test_next_accounting_day_runs_normally(
    knowledge: Path,
    cache: Path,
    model: MagicMock,
    lock_acquires: list[int],
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    from athenaeum.librarian import _load_timestamp_stamp, _write_timestamp_stamp

    # Yesterday: the limit was hit and the notice marker written for that day.
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    _spend(cache, 25.0, when=yesterday)
    marker = cache / "spend-limit-notice.json"
    _write_timestamp_stamp(
        marker, yesterday.replace(hour=0, minute=0, second=0, microsecond=0)
    )
    # Readable, so it is stale on purpose rather than ignored as malformed.
    assert _load_timestamp_stamp(marker) is not None

    # Today: yesterday's spend no longer counts, so the tick runs normally.
    rc, summary = _tick(knowledge, cache, capsys)
    assert rc == 0
    assert lock_acquires == [1]  # positive control: the run really started
    assert summary["trigger"] != "per-day-spend-limit"
    assert summary["noop"] is False
    assert summary["compiled"] == 1

    # Later the same day the limit is hit again: the stale marker does not
    # suppress the first warning of the new accounting day.
    _spend(cache, 25.0)
    (knowledge / "raw" / "sessions" / "20240411T120000Z-bbccddee.md").write_text(
        "---\nuid: p-0002\ntype: person\nname: Bob\ntags: [active]\naccess: internal\n"
        "---\n\nNotes about Bob.\n"
    )
    (cache / "reasoning-trigger-stamp.json").unlink()  # the backstop fires again
    lock_acquires.clear()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc, summary = _tick(knowledge, cache, capsys)
    assert rc == 0
    assert lock_acquires == []
    assert summary["trigger"] == "per-day-spend-limit"
    warned = [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and "spending limit" in r.getMessage()
    ]
    assert len(warned) == 1


def test_dry_run_skips_the_check(
    knowledge: Path,
    cache: Path,
    model: MagicMock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _spend(cache, 25.0)
    rc = main(
        [
            "ingest",
            "--if-triggered",
            "--dry-run",
            "--path",
            str(knowledge),
            "--cache-dir",
            str(cache),
        ]
    )
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary.get("trigger") != "per-day-spend-limit"
    assert "spend_limit" not in summary
    assert rc in (0, 3)


def test_check_failure_fails_open_to_the_run_path(
    knowledge: Path,
    cache: Path,
    model: MagicMock,
    lock_acquires: list[int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import athenaeum._cmd_index as cmd_index

    def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("ledger exploded")

    monkeypatch.setattr(cmd_index, "_per_day_limit_reached", _boom)
    rc, summary = _tick(knowledge, cache, capsys)
    assert rc == 0
    assert lock_acquires == [1]
    assert summary["compiled"] == 1


def test_marker_failure_fails_open_to_the_run_path(
    knowledge: Path,
    cache: Path,
    model: MagicMock,
    lock_acquires: list[int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import athenaeum._cmd_index as cmd_index

    def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("marker unreadable")

    _spend(cache, 25.0)
    monkeypatch.setattr(cmd_index, "_log_spend_limit_once", _boom)
    rc, _summary = _tick(knowledge, cache, capsys)
    assert lock_acquires == [1]
    assert rc == 3  # the old path: refused at the first file


def test_limit_with_room_left_still_runs(
    knowledge: Path,
    cache: Path,
    model: MagicMock,
    lock_acquires: list[int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _spend(cache, 5.0)
    rc, summary = _tick(knowledge, cache, capsys)
    assert rc == 0
    assert lock_acquires == [1]
    assert summary["compiled"] == 1


def test_unfired_trigger_keeps_its_own_reason(
    knowledge: Path,
    cache: Path,
    model: MagicMock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Over the limit with nothing to do stays an idle ``none`` tick."""
    _tick(knowledge, cache, capsys)  # compiles, stamps
    _spend(cache, 25.0)
    rc, summary = _tick(knowledge, cache, capsys)
    assert rc == 0
    assert summary["trigger"] == "none"
    assert "spend_limit" not in summary


# ---------------------------------------------------------------------------
# per_day_limit_reached agrees with ceiling_tripped
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spent,reached", [(5.0, False), (19.99, False), (20.0, True), (25.0, True)]
)
def test_api_verdict_matches_ceiling_tripped(
    cache: Path, spent: float, reached: bool
) -> None:
    _spend(cache, spent)
    quiet = spend.per_day_limit_reached(provider="anthropic")
    tripped = spend.ceiling_tripped(TokenUsage(), provider="anthropic")
    assert (quiet is not None) is reached
    assert (tripped is not None and tripped.startswith("per-day")) is reached


@pytest.mark.parametrize("tokens,reached", [(500, False), (1000, True), (5000, True)])
def test_subscription_verdict_matches_ceiling_tripped(
    cache: Path, monkeypatch: pytest.MonkeyPatch, tokens: int, reached: bool
) -> None:
    monkeypatch.setenv("ATHENAEUM_SPEND_MAX_TOKENS_PER_DAY", "1000")
    with (cache / "spend.jsonl").open("a") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "provider": "claude-cli",
                    "input_tokens": tokens,
                }
            )
            + "\n"
        )
    config: dict[str, Any] = {}
    quiet = spend.per_day_limit_reached(provider="claude-cli", config=config)
    tripped = spend.ceiling_tripped(TokenUsage(), provider="claude-cli", config=config)
    assert (quiet is not None) is (tripped is not None)
    assert (quiet is not None) is reached
