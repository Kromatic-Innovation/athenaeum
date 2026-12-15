# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3859: the librarian retire, finalize and run-level file writers are bound.

One test per entry point of group G12 (``_run_retire``, ``_run_finalize_phase``,
``_run_audit_nightly_drain_phase``, ``_write_stuck_ledger``,
``_write_quarantine_candidates``, ``_write_deferred_manifest`` and ``rebuild_index``),
each driving the REAL function inside ``record_unbound_writes``, asserting the write
happened and that no write site of the group's modules took the unbound branch.
``test_negative_control_*`` hide every owning store from the views and show the
recorder then sees the same runs write unbound, so the assertions can fail.
"""

from __future__ import annotations

import contextlib

import dataclasses
import gc
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum.librarian import (
    _run_audit_nightly_drain_phase,
    _run_finalize_phase,
    _run_retire,
    _write_deferred_manifest,
    _write_quarantine_candidates,
    _write_stuck_ledger,
    rebuild_index,
)
from athenaeum.storage import facade as facade_mod
from athenaeum.storage import wiki_dir
from tests.test_audit_queue import _FakeBatchClient
from tests.test_librarian_audit_nightly_drain_phase import _make_ctx as _drain_ctx
from tests.test_librarian_audit_nightly_drain_phase import _page
from tests.test_librarian_zero_yield import _finalize_ctx
from tests.test_retire_index_sweep_682 import _config, _knowledge_root, _landed_entry
from tests.unbound_writes import UnboundWrites, record_unbound_writes

_GROUP = (
    "audit.py",
    "librarian.py",
    "retire.py",
    "stuck_ledger.py",
    "verdicts.py",
)


def _settle(root: Path | None = None) -> None:
    """Drop every store set-up opened, so only the entry point can open one."""
    with facade_mod._RETAINED_LOCK:
        facade_mod._RETAINED.clear()
    gc.collect()
    if root is not None:
        live = [f for f in facade_mod._OPEN_FACADES if facade_mod._is_root_of(f, str(root))]
        assert not live, f"set-up left {len(live)} live store(s) on {root}"


@pytest.fixture(autouse=True)
def _fresh_stores() -> Iterator[None]:
    _settle()
    yield
    _settle()


def _assert_bound(writes: UnboundWrites) -> None:
    assert not writes.from_modules(*_GROUP), writes.describe()




def _retire_scenario(tmp_path: Path) -> tuple[Path, Callable[[], None]]:
    kr, member, scope_name = _knowledge_root(tmp_path)
    entry = _landed_entry(scope_name)

    def run() -> None:
        report = _run_retire(
            [entry], kr, config=_config(), dry_run=False, projects_root=None
        )
        assert report is not None and report.committed is True
        assert not member.exists()  # the raw delete
        index = (kr / "raw" / "auto-memory" / scope_name / "MEMORY.md").read_text("utf-8")
        assert "project_repo_owned_skills_contract.md" not in index  # the index sweep put

    return kr, run


def _finalize_scenario(tmp_path: Path) -> tuple[Path, Callable[[], None]]:
    from athenaeum.storage.runlock import RunLock

    ctx = _finalize_ctx(tmp_path)
    ctx.config = {"librarian": {"verdict_ledger_enabled": True}}
    kr = ctx.knowledge_root
    lock = RunLock(kr)
    ctx.lock = lock

    def run() -> None:
        with lock:
            _run_finalize_phase(ctx)
        ledger = ctx.wiki_root / "_verdicts"
        assert ledger.is_dir()  # ensure_ledger_initialized: mkdir
        assert any(ledger.iterdir())  # the epoch registry put (and its night edit)

    return kr, run


def _drain_scenario(tmp_path: Path) -> tuple[Path, Callable[[], None]]:
    ctx = _drain_ctx(tmp_path, config={"audit": {"nightly_max_pages": 2}})
    ctx.wiki_root.mkdir(parents=True)
    for i in range(2):
        _page(ctx.wiki_root, f"p{i}.md", f"uid{i}")
    ctx.classify_client = _FakeBatchClient()

    def run() -> None:
        _run_audit_nightly_drain_phase(ctx)
        assert ctx.audit_nightly_drain_summary is not None
        assert ctx.audit_nightly_drain_summary["reaudited"] == 2  # _apply_verdict: put

    return ctx.knowledge_root, run


def _stuck_scenario(tmp_path: Path) -> tuple[Path, Callable[[], None]]:
    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    ledger: dict[str, Any] = {"sessions/x.md": {"hash": "h", "failures": 3}}

    def run() -> None:
        _write_stuck_ledger(wiki, ledger)  # put
        assert (wiki / "_stuck_files.json").is_file()
        _write_stuck_ledger(wiki, {})  # delete
        assert not (wiki / "_stuck_files.json").exists()

    return tmp_path / "knowledge", run


def _quarantine_scenario(tmp_path: Path) -> tuple[Path, Callable[[], None]]:
    from athenaeum.librarian import QUARANTINE_CANDIDATE_MANIFEST_NAME

    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    path = wiki / QUARANTINE_CANDIDATE_MANIFEST_NAME

    def run() -> None:
        _write_quarantine_candidates(wiki, {"sessions/x.md": {"violations": 1}})  # _write_text
        assert path.is_file()
        _write_quarantine_candidates(wiki, {})  # _remove_path
        assert not path.exists()

    return tmp_path / "knowledge", run


def _deferred_scenario(tmp_path: Path) -> tuple[Path, Callable[[], None]]:
    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)

    def run() -> None:
        path = _write_deferred_manifest(wiki, ["raw/a.md"], api_calls=3, budget=3)
        assert path.is_file()

    return tmp_path / "knowledge", run


def _rebuild_scenario(tmp_path: Path) -> tuple[Path, Callable[[], None]]:
    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "a.md").write_text(
        "---\nuid: a1\nname: Alpha\ntype: concept\n---\nBody.\n", encoding="utf-8"
    )

    def run() -> None:
        rebuild_index(wiki)
        assert "Alpha" in (wiki / "_index.md").read_text("utf-8")

    return tmp_path / "knowledge", run


_SCENARIOS = {
    "_run_retire": _retire_scenario,
    "_run_finalize_phase": _finalize_scenario,
    "_run_audit_nightly_drain_phase": _drain_scenario,
    "_write_stuck_ledger": _stuck_scenario,
    "_write_quarantine_candidates": _quarantine_scenario,
    "_write_deferred_manifest": _deferred_scenario,
    "rebuild_index": _rebuild_scenario,
}


@pytest.mark.parametrize("name", list(_SCENARIOS))
def test_entry_point_writes_are_bound(name: str, tmp_path: Path) -> None:
    root, run = _SCENARIOS[name](tmp_path)
    _settle(root)
    with record_unbound_writes() as writes:
        run()
    _assert_bound(writes)


@pytest.mark.parametrize("name", list(_SCENARIOS))
def test_negative_control_unowned_views_are_seen_unbound(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no store owning any view, the same run writes unbound, and the recorder says so."""
    root, run = _SCENARIOS[name](tmp_path)
    _settle(root)
    original = wiki_dir.DirView._access

    def _unowned(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return dataclasses.replace(original(self, *args, **kwargs), facade=None)

    monkeypatch.setattr(wiki_dir.DirView, "_access", _unowned)
    # The refusal is live (athenaeum#3646): with no store owning the views, the run is
    # refused at its first store write and stops there. Every row being bound is now
    # enforced by the positive tests (an unbound row raises); the control shows the
    # scenario reaches store writes and that the refusal stops it.
    with record_unbound_writes() as writes, contextlib.suppress(Exception):
        run()
    assert writes.refused, f"the store-less run was not refused:\n{writes.describe()}"
