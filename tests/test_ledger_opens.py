# SPDX-License-Identifier: Apache-2.0
"""The record that names what opened an access ledger when a test says nothing changed."""

from __future__ import annotations

import threading
from pathlib import Path

from athenaeum.storage import local
from tests import ledger_opens


def test_an_open_from_another_thread_is_named_with_its_stack(tmp_path: Path) -> None:
    def opened_elsewhere() -> None:
        local.ledger("access_audit", cache_dir=tmp_path).ensure_writable()

    thread = threading.Thread(target=opened_elsewhere, name="a-stray-thread")
    thread.start()
    thread.join()

    text = ledger_opens.report()

    assert str(tmp_path / "access-audit.jsonl") in text
    assert "thread=a-stray-thread" in text
    assert "opened_elsewhere" in text
    assert "existed before: False" in text


def test_another_file_is_not_recorded(tmp_path: Path) -> None:
    local.ledger("spend_ledger", override=tmp_path / "spend.jsonl").ensure_writable()

    assert str(tmp_path / "spend.jsonl") not in ledger_opens.report()


def test_a_lease_thread_that_does_not_end_is_named() -> None:
    before = ledger_opens.lease_threads()
    stop = threading.Event()
    thread = threading.Thread(target=stop.wait, name="athenaeum-lease-probe", daemon=True)
    thread.start()
    try:
        named = ledger_opens.join_lease_threads(timeout=0.05, before=before)
        assert named == ["athenaeum-lease-probe"]
        later = ledger_opens.lease_threads()
        assert ledger_opens.join_lease_threads(timeout=0.05, before=later) == []
    finally:
        stop.set()
        thread.join()
