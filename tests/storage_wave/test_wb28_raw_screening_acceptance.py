# SPDX-License-Identifier: Apache-2.0
"""Acceptance test for lane wb28-raw-screening (athenaeum#3242).

Part of the storage epic, athenaeum#3221. Red until the lane's modules reach
files, git and processes only through ``athenaeum.storage``. The lane removes
the ``storage_wave`` marker from the tests it makes pass. Helpers:
``tests/storage_wave/support.py``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import raw_screening, sensitivity
from athenaeum.storage import local, raw_hold
from tests.storage_wave.support import assert_lane_clean
from tests.test_3178_raw_screen_hold import (
    DISCARDED,
    RAW_REL,
    ROUTED,
    _cfg,
    _kb,
    _put_raw,
    _TokenRecognizer,
)

LANE = "wb28-raw-screening"


def test_modules_use_only_the_storage_seam() -> None:
    assert_lane_clean(LANE)


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sensitivity, "_REGISTERED_RECOGNIZERS", dict(sensitivity._REGISTERED_RECOGNIZERS)
    )
    sensitivity.register_recognizer(_TokenRecognizer(), replace=True)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(raw_screening, "_EMITTED", set())
    monkeypatch.setattr(raw_hold, "EXTRA_RAW_ROOTS", {})
    from athenaeum.storage.backends import git as git_backend

    monkeypatch.setattr(git_backend, "_RAW_HOLDS", {})


_HELD: list[Any] = []


@pytest.fixture(autouse=True)
def _close_held():
    yield
    while _HELD:
        close = getattr(_HELD.pop(), "close", None)
        if callable(close):
            close()


def _open(kb: Path, cfg: dict[str, Any]) -> Any:
    """The store over *kb* with the test's own configuration (athenaeum#3919)."""
    from athenaeum import storage
    from athenaeum.request_context import RequestContext

    with storage.acting_as(RequestContext.system("cli")):
        facade = storage.open_facade(cfg, kb)
    _HELD.append(facade)
    return facade


def _ledger(kb: Path, store: Any) -> dict[str, Any]:
    area, name = raw_screening._ledger_object(store, None)
    return json.loads(area.read(name).decode("utf-8"))["files"]


def _inject_once(
    monkeypatch: pytest.MonkeyPatch, target: str, before: Callable[[], None]
) -> list[int]:
    """Run *before* once, ahead of the first call to ``raw_screening.<target>``."""
    real = getattr(raw_screening, target)
    calls: list[int] = []

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            before()
        return real(*args, **kwargs)

    monkeypatch.setattr(raw_screening, target, wrapper)
    return calls


def test_mark_processed_racing_a_screen_pass_is_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    store = _open(kb, cfg)
    _put_raw(kb, f"Mail {ROUTED} and {DISCARDED}.\n")
    area, name = raw_screening._ledger_object(store, None)

    def concurrent_mark() -> None:
        body = {"version": 1, "files": {"raw/other.md": {"sha": "ab", "state": "processed"}}}
        area.put(name, json.dumps(body).encode("utf-8"))

    calls = _inject_once(monkeypatch, "_save_ledger", concurrent_mark)
    report = raw_screening.screen_raw_intake(store, cfg)
    assert report.screened == 1
    assert len(calls) == 2  # the conflicting write, then the re-planned one
    files = _ledger(kb, store)
    assert files["raw/other.md"] == {"sha": "ab", "state": "processed"}
    assert files[RAW_REL]["state"] == raw_screening.STATE_SCREENED


def test_mark_processed_re_plans_against_a_concurrent_screen_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path / "vault", extra_routes=[{"page_type": "secret_page", "to": ["vault"]}])
    kb = _kb(tmp_path, cfg)
    store = _open(kb, cfg)
    raw = _put_raw(kb, "no declared type here\n")
    area, name = raw_screening._ledger_object(store, None)

    def concurrent_screen() -> None:
        body = {"version": 1, "files": {"raw/src/x.md": {"sha": "cd", "state": "screened"}}}
        area.put(name, json.dumps(body).encode("utf-8"))

    calls = _inject_once(monkeypatch, "_save_ledger", concurrent_screen)
    assert raw_screening.mark_processed(store, cfg, raw) is True
    assert len(calls) == 2
    files = _ledger(kb, store)
    assert files["raw/src/x.md"]["state"] == "screened"
    assert files[RAW_REL]["state"] == raw_screening.STATE_PROCESSED


def test_ledger_conflicts_are_bounded_then_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    store = _open(kb, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    attempts: list[int] = []

    def always_conflicts(*_a: Any, **_k: Any) -> None:
        attempts.append(1)
        raise raw_screening.ConflictError("always")

    monkeypatch.setattr(raw_screening, "_save_ledger", always_conflicts)
    with pytest.raises(raw_screening.ConflictError):
        raw_screening.screen_raw_intake(store, cfg)
    assert len(attempts) == raw_screening._MAX_RETRIES


def test_a_file_rewritten_under_the_screen_is_re_planned_not_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    store = _open(kb, cfg)
    raw = _put_raw(kb, f"Mail {ROUTED}.\n")

    def concurrent_edit() -> None:
        raw.write_text(f"Mail {ROUTED}. Appended later: {DISCARDED}.\n", encoding="utf-8")

    calls = _inject_once(monkeypatch, "atomic_write_text", concurrent_edit)
    report = raw_screening.screen_raw_intake(store, cfg)
    assert report.failed == []
    assert report.screened == 1
    assert len(calls) == 2
    text = raw.read_text(encoding="utf-8")
    assert ROUTED not in text and DISCARDED not in text and "Appended later" in text
    assert _ledger(kb, store)[RAW_REL]["state"] == raw_screening.STATE_SCREENED


def test_a_refused_rewrite_propagates_and_is_not_a_failed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    store = _open(kb, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")

    def refuse(*_a: Any, **_k: Any) -> None:
        raise local.LocalRefusal("refused")

    monkeypatch.setattr(raw_screening, "atomic_write_text", refuse)
    with pytest.raises(local.LocalRefusal):
        raw_screening.screen_raw_intake(store, cfg)


def test_a_refused_ledger_write_propagates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path / "vault", extra_routes=[{"page_type": "secret_page", "to": ["vault"]}])
    kb = _kb(tmp_path, cfg)
    store = _open(kb, cfg)
    raw = _put_raw(kb, "no declared type here\n")

    def refuse(*_a: Any, **_k: Any) -> None:
        raise local.LocalRefusal("refused")

    monkeypatch.setattr(raw_screening, "_save_ledger", refuse)
    with pytest.raises(local.LocalRefusal):
        raw_screening.mark_processed(store, cfg, raw)
    with pytest.raises(local.LocalRefusal):
        raw_screening.screen_raw_intake(store, cfg)
