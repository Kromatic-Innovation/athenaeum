# SPDX-License-Identifier: Apache-2.0
"""Asking whether the access audit log can be written does not create it, and a store
writes to the cache it was opened with (athenaeum#3181)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from athenaeum import access
from athenaeum.storage import ledger_bounds
from athenaeum.storage.facade import open_store
from tests.test_access_ledger_bounds_4171 import CLI, _config

POLICY = {
    "version": 2,
    "operator": "person:ada",
    "stores": {"main": {"location": "wiki-markdown-embedded"}, "v": {"location": "vault"}},
    "grants": [{"to": "owner", "rights": ["read"], "on": "v"}],
}


def _log(cache: Path) -> Path:
    return cache / "access-audit.jsonl"


@pytest.fixture(autouse=True)
def _nothing_pending() -> object:
    ledger_bounds.flush()
    yield
    ledger_bounds.flush()


def _open(tmp_path: Path, config: dict[str, object]) -> object:
    root = tmp_path / "knowledge"
    return open_store(config, root, create=True, authorizer=access.authorizer(config, root))


@pytest.mark.parametrize("policy", [False, True], ids=["no-policy", "policy"])
def test_counting_a_read_writes_only_to_the_store_that_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: bool
) -> None:
    mine, later = tmp_path / "mine", tmp_path / "later"
    mine.mkdir()
    later.mkdir()
    extra = {"access": POLICY} if policy else {}
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(mine))
    store = _open(tmp_path, _config(**extra))
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(later))  # a later test, or caller
    store._gate(CLI, "read", ["vault"])
    assert not _log(later).exists()
    assert not _log(mine).exists()  # asking did not create it
    ledger_bounds.flush()
    assert _log(mine).read_text(encoding="utf-8").strip() and not _log(later).exists()


@pytest.mark.parametrize("how", ["folder-closed", "file-closed", "a-directory"])
def test_a_log_that_cannot_be_written_is_still_said_so(tmp_path: Path, how: str) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    ledger = ledger_bounds.Segments(cache).active()
    assert ledger.could_append() and not _log(cache).exists()
    if how == "folder-closed":
        cache.chmod(0o500)
    elif how == "a-directory":
        _log(cache).mkdir()
    else:
        _log(cache).write_text("")
        _log(cache).chmod(0o400)
    try:
        assert not ledger.could_append()
    finally:
        cache.chmod(0o700)


def test_a_hard_linked_log_and_a_dangling_cache_folder_are_said_so(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    _log(cache).write_text("")
    os.link(_log(cache), tmp_path / "other-name")
    assert not ledger_bounds.Segments(cache).active().could_append()
    link = tmp_path / "gone"
    link.symlink_to(tmp_path / "nowhere")
    assert not ledger_bounds.Segments(link).active().could_append()


def test_a_folder_that_cannot_be_read_is_said_so(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    cache.chmod(0o300)
    try:
        assert not ledger_bounds.Segments(cache).active().could_append()
    finally:
        cache.chmod(0o700)


def test_the_decision_log_follows_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine, later = tmp_path / "mine", tmp_path / "later"
    mine.mkdir()
    later.mkdir()
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(mine))
    store = _open(tmp_path, _config(access=POLICY))
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(later))  # a later test, or caller
    store._gate(CLI, "read", ["vault"])
    ledger_bounds.flush()
    assert _log(mine).read_text(encoding="utf-8").strip()
    assert any(path.is_file() for path in (mine / "access-decisions").rglob("*"))
    assert list(later.iterdir()) == []
