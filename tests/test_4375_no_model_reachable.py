# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#4375 — a missing login or key puts no note on hold.

Each test runs the compile over a fake provider error; no model is called.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import anthropic
import httpx
import pytest

from athenaeum import provider
from athenaeum.librarian import run
from athenaeum.provider import (
    ClaudeCliLoginRefusedError,
    ClaudeCliNotLoggedInError,
    is_model_access_error,
)
from athenaeum.run_bookkeeping import stuck_backoff_window_open
from athenaeum.status import status
from athenaeum.stuck_ledger import _is_retired_entry, load_stuck_ledger, write_stuck_ledger
from tests.test_batch_mode import (
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _store_over,
)
from tests.test_librarian_deadline import _seed_knowledge_root

T0 = datetime(2026, 8, 30, 12, 0, 0, tzinfo=timezone.utc)
NO_KEY = (
    '"Could not resolve authentication method. Expected one of api_key, auth_token, '
    'or credentials to be set."'
)


def _refused(code: int, error_type: str | None) -> anthropic.APIStatusError:
    cls = anthropic.AuthenticationError if code == 401 else anthropic.PermissionDeniedError
    body = {"error": {"type": error_type, "message": "no"}} if error_type else "<html>"
    request = httpx.Request("POST", "https://api.example.com/v1/messages")
    return cls("refused", response=httpx.Response(code, request=request), body=body)


UNREACHABLE = {
    "not-logged-in": lambda: ClaudeCliNotLoggedInError("claude CLI is not logged in."),
    "login-refused": lambda: ClaudeCliLoginRefusedError("the claude CLI's login was refused."),
    "no-key": lambda: TypeError(NO_KEY),
    "key-refused": lambda: _refused(401, "authentication_error"),
    "key-lacks-permission": lambda: _refused(403, "permission_error"),
}


class _FakeCompile:
    """Stands in for ``process_one``: raises *error*, or compiles when it is ``None``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, error: Exception | None) -> None:
        self.error = error
        self.calls = 0
        self.answered = 0
        monkeypatch.setattr("athenaeum.librarian.process_one", self)

    def __call__(self, raw: Any, *args: Any, usage: Any = None, **kwargs: Any) -> Any:
        from athenaeum.models import ProcessingResult

        self.calls += 1
        if self.answered:
            usage.api_calls += self.answered
        if self.error is not None:
            raise self.error
        return ProcessingResult(raw_file=raw)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    for name in (
        "ATHENAEUM_MAX_API_CALLS",
        "ATHENAEUM_STUCK_FILE_THRESHOLD",
        "ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    return _seed_knowledge_root(tmp_path, n_files=2)


def _run(root: Path, minutes: int = 0) -> tuple[int, dict[str, Any]]:
    stats: dict[str, Any] = {}
    code = run(
        _store_over(root),
        max_api_calls=100,
        max_runtime=0,
        out_run_stats=stats,
        now=T0 + timedelta(minutes=minutes),
    )
    return code, stats


def _ledger(root: Path) -> dict[str, dict[str, Any]]:
    return load_stuck_ledger(_store_over(root))


@pytest.mark.parametrize("cause", sorted(UNREACHABLE))
def test_each_cause_is_a_missing_login_or_key(cause: str) -> None:
    """The question a run asks of a failure; whole runs of some of them are below."""
    assert is_model_access_error(UNREACHABLE[cause]())


# One the claude CLI raises, the two statuses the API refuses a key with, and the error of the
# SDK without a key, whose class is one that a fault in the code has too.
@pytest.mark.parametrize(
    "cause", ["key-lacks-permission", "key-refused", "no-key", "not-logged-in"]
)
def test_no_note_is_held_and_the_next_run_compiles(
    cause: str, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeCompile(monkeypatch, UNREACHABLE[cause]())
    for attempt in range(1, 6):  # past the threshold of three failures
        code, stats = _run(root, minutes=attempt)
        assert code == 1
        assert fake.calls == 2 * attempt, "every run tries every note"
        assert stats["backoff_skipped_files"] == stats["stuck_files"] == []
    assert {(e["failures"], e["escalated"]) for e in _ledger(root).values()} == {(0, False)}
    failure = status(_store_over(root))["last_compile_failure"]
    assert failure is not None and failure["files_failing"] == 2

    fake.error = None
    code, _stats = _run(root, minutes=6)
    assert (code, fake.calls) == (0, 12)
    assert _ledger(root) == {}


@pytest.mark.parametrize(
    "error",
    [
        ValueError("bad note"),
        TypeError("unsupported operand"),
        _refused(403, None),  # a firewall in front of the API, not the API
    ],
    ids=["value", "type", "firewall"],
)
def test_a_note_that_fails_by_itself_is_still_held(
    error: Exception,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = _FakeCompile(monkeypatch, error)
    _run(root)
    with caplog.at_level(logging.INFO):
        _code, stats = _run(root, minutes=5)
    assert fake.calls == 2
    assert len(stats["backoff_skipped_files"]) == 2
    held = [m for m in caplog.messages if m.startswith("Nothing compiled")]
    assert held == [
        "Nothing compiled: 2 raw file(s) found, all on hold. 2 failed before and "
        "will be tried again at the first run after 2026-08-30T13:00:00Z."
    ]
    assert "Nothing to do" not in caplog.text


def test_a_note_set_aside_for_good_is_said_to_wait_for_an_edit(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_THRESHOLD", "1")
    _FakeCompile(monkeypatch, ValueError("bad note"))
    _run(root)
    with caplog.at_level(logging.INFO):
        _run(root, minutes=600)
    assert "2 failed too many times and will not be tried again until edited" in caplog.text


def test_a_wait_longer_than_the_calendar_is_still_a_wait() -> None:
    entry = {"failures": 99, "last_failed": "2026-08-30T12:00:00Z"}
    assert stuck_backoff_window_open(entry, base_seconds=3600, now=T0)


def test_a_login_failure_leaves_an_earlier_count_and_wait_alone(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeCompile(monkeypatch, ValueError("bad note"))
    _run(root)
    fake.error = UNREACHABLE["not-logged-in"]()
    _run(root, minutes=61)
    assert {(e["failures"], e["last_error"]) for e in _ledger(root).values()} == {
        (1, "ValueError")
    }
    fake.error = None
    _run(root, minutes=62)
    assert fake.calls == 6
    assert _ledger(root) == {}


def test_a_note_one_model_answered_for_is_counted(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One key works and another is refused: without a hold the answer that was paid
    for would be bought again on every run."""
    fake = _FakeCompile(monkeypatch, UNREACHABLE["key-refused"]())
    fake.answered = 1
    _run(root)
    _run(root, minutes=5)
    assert fake.calls == 2
    assert {e["failures"] for e in _ledger(root).values()} == {1}


EARLIER = [
    ("ClaudeCliNotLoggedInError", "claude CLI is not logged in."),
    ("RuntimeError", "claude CLI exited 1: Invalid API key (from stdout)"),
    ("TypeError", NO_KEY),
    ("AuthenticationError", "refused status_code=401"),
    ("BatchRequestError:authentication_error", "invalid x-api-key"),
]


@pytest.mark.parametrize(("error", "detail"), EARLIER)
def test_each_hold_from_an_earlier_version_is_one_to_release(error: str, detail: str) -> None:
    """What loading the list asks of an entry. It reads neither the count nor the escalation."""
    entry = {"last_error": error, "last_error_detail": detail, "failures": 3, "escalated": True}
    assert _is_retired_entry(entry)
    assert not _is_retired_entry({**entry, "counted_access_error": True})


# A hold that waits and one that was escalated, of a live run and of a batch.
@pytest.mark.parametrize(
    ("failures", "error", "detail"), [(1, *EARLIER[0]), (3, *EARLIER[4])], ids=["1", "3"]
)
def test_holds_from_an_earlier_version_are_released(
    failures: int, error: str, detail: str, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeCompile(monkeypatch, ValueError("bad note"))
    _run(root)
    old = _ledger(root)
    for entry in old.values():
        entry.update(
            last_error=error,
            last_error_detail=detail,
            failures=failures,
            escalated=failures >= 3,
        )
    write_stuck_ledger(_store_over(root), old)

    fake.error = None
    _run(root, minutes=5)
    assert fake.calls == 4
    assert _ledger(root) == {}


def test_other_holds_from_an_earlier_version_are_kept(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeCompile(monkeypatch, RuntimeError("claude CLI exited 1: segfault"))
    _run(root)
    _run(root, minutes=5)
    assert fake.calls == 2


@pytest.mark.parametrize(
    "error",
    [
        anthropic.APITimeoutError(httpx.Request("POST", "https://api.example.com")),
        RuntimeError("claude CLI exited 1: Credit balance is too low"),
        ValueError("the note says: please run /login"),
    ],
    ids=["timeout", "billing", "note-text"],
)
def test_other_failures_are_not_a_missing_login(error: Exception) -> None:
    assert not is_model_access_error(error)


@pytest.mark.parametrize(
    "text",
    [
        "Invalid API key · Please run /login",
        "Failed to authenticate. API Error: 401",
        "OAuth token has expired",
    ],
)
def test_the_cli_reports_a_refused_login(text: str) -> None:
    error = provider._claude_cli_exit_error(1, text, "")
    assert isinstance(error, ClaudeCliLoginRefusedError)
    assert "/login" in str(error)
    envelope = f'{{"type": "result", "is_error": true, "result": "{text}"}}'
    with pytest.raises(ClaudeCliLoginRefusedError):
        provider.ClaudeCliClient()._parse_envelope(envelope, "m")
