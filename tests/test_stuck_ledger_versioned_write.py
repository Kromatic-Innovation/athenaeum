# SPDX-License-Identifier: Apache-2.0
"""The stuck ledger replaces only the version it loaded (athenaeum#3554)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum.stuck_ledger import (
    STUCK_MANIFEST_NAME,
    load_stuck_ledger,
    write_stuck_ledger,
)

ENTRY = {"failures": 1}


def _on_disk(wiki: Path) -> dict[str, object]:
    return json.loads((wiki / STUCK_MANIFEST_NAME).read_text())["files"]


def test_load_then_write_round_trips(store, tmp_path: Path) -> None:
    write_stuck_ledger(store, {"a/x.md": ENTRY})
    ledger = load_stuck_ledger(store)
    ledger["a/y.md"] = ENTRY
    write_stuck_ledger(store, ledger)
    assert set(_on_disk(tmp_path / "wiki")) == {"a/x.md", "a/y.md"}


def test_a_write_since_the_load_is_not_overwritten(
    store, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_stuck_ledger(store, {"a/x.md": ENTRY})
    ledger = load_stuck_ledger(store)
    # Another process rewrites the ledger between our load and our write.
    (tmp_path / "wiki" / STUCK_MANIFEST_NAME).write_text(
        json.dumps({"updated": "t", "files": {"theirs.md": ENTRY}})
    )
    ledger["mine.md"] = ENTRY
    with caplog.at_level("WARNING"):
        write_stuck_ledger(store, ledger)
    assert set(_on_disk(tmp_path / "wiki")) == {"theirs.md"}
    assert "not overwriting" in caplog.text


def test_a_file_created_since_an_absent_load_is_not_overwritten(store, tmp_path: Path) -> None:
    assert load_stuck_ledger(store) == {}
    (tmp_path / "wiki").mkdir(exist_ok=True)
    (tmp_path / "wiki" / STUCK_MANIFEST_NAME).write_text(
        json.dumps({"updated": "t", "files": {"theirs.md": ENTRY}})
    )
    write_stuck_ledger(store, {"mine.md": ENTRY})
    assert set(_on_disk(tmp_path / "wiki")) == {"theirs.md"}


def test_an_emptying_write_keeps_a_file_changed_since_the_load(store, tmp_path: Path) -> None:
    write_stuck_ledger(store, {"a/x.md": ENTRY})
    load_stuck_ledger(store)
    (tmp_path / "wiki" / STUCK_MANIFEST_NAME).write_text(
        json.dumps({"updated": "t", "files": {"theirs.md": ENTRY}})
    )
    write_stuck_ledger(store, {})
    assert set(_on_disk(tmp_path / "wiki")) == {"theirs.md"}


def test_a_write_with_no_load_is_unconditional(store, tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir(exist_ok=True)
    (tmp_path / "wiki" / STUCK_MANIFEST_NAME).write_text(json.dumps({"updated": "t", "files": {}}))
    write_stuck_ledger(store, {"mine.md": ENTRY})
    assert set(_on_disk(tmp_path / "wiki")) == {"mine.md"}


def test_the_next_write_after_a_conflict_is_not_unconditional(store, tmp_path: Path) -> None:
    write_stuck_ledger(store, {"a/x.md": ENTRY})
    load_stuck_ledger(store)
    (tmp_path / "wiki" / STUCK_MANIFEST_NAME).write_text(
        json.dumps({"updated": "t", "files": {"theirs.md": ENTRY}})
    )
    write_stuck_ledger(store, {"mine.md": ENTRY})  # conflict: skipped
    fresh = load_stuck_ledger(store)
    fresh["mine.md"] = ENTRY
    write_stuck_ledger(store, fresh)
    assert set(_on_disk(tmp_path / "wiki")) == {"theirs.md", "mine.md"}
