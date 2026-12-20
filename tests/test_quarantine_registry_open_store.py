# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3850: the small CLI writers run under an open store.

One test per entry point: index registry (inside the root, and ``--out`` outside it,
written through ``local.export``), recompile generic-headings / plan, recover-parked
restore / resolve, quarantine requeue / release, and test-mcp (a store opened on its
scratch root). Each drives the handler on a fresh knowledge root inside
``record_unbound_writes`` and asserts the write happened and that no write site of the
group's modules took the unbound branch. Appends and moves reach the recorder as their
``put`` and ``delete`` operations.
"""

from __future__ import annotations

import argparse
import gc
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.quarantine import list_pending_quarantine
from tests import test_oversize_merge_2078 as _oversize
from tests.test_generic_heading_gate_3538 import _page
from tests.test_page_recompile_plan import _BODY, _plan_responses, _StubClient, _write_page
from tests.test_quarantine_retry_2075 import _legacy_park
from tests.unbound_writes import record_unbound_writes


def _kstore(directory: Path) -> Any:
    """The store over the knowledge root that holds *directory* (``wiki`` or ``raw``)
    (athenaeum#3919)."""
    from athenaeum.storage import as_store

    return as_store(directory.parent)



_GROUP = (
    "_cmd_index.py",
    "_cmd_query.py",
    "page_recompile_generic.py",
    "page_recompile_plan.py",
    "parked_recovery.py",
    "quarantine.py",
    "tiers.py",
)
_NAME = "20240407T120000Z-aaaaaaaa.md"


def _assert_bound(writes) -> None:
    assert not writes.from_modules(*_GROUP), writes.describe()


def test_index_registry_writes_bound(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    with record_unbound_writes() as writes:
        assert main(["registry", "--path", str(tmp_path)]) == 0
    assert (tmp_path / "registry.json").is_file()
    _assert_bound(writes)


def test_recompile_generic_headings_apply_writes_bound(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    _page(tmp_path / "wiki", "a-open-questions.md", "Open Questions", "aaaa1111")
    with record_unbound_writes() as writes:
        argv = ["recompile", "generic-headings", "--path", str(tmp_path), "--apply"]
        assert main(argv) == 0
    assert "needs_split: true" in (tmp_path / "wiki" / "a-open-questions.md").read_text()
    _assert_bound(writes)


def test_recompile_plan_ledger_append_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum._cmd_recompile as cmd
    from athenaeum.page_recompile import segment_page

    knowledge = tmp_path / "knowledge"
    wiki = knowledge / "wiki"
    wiki.mkdir(parents=True)
    _write_page(wiki, uid="c-acme", name="Acme", body=_BODY)
    client = _StubClient(_plan_responses(segment_page(_BODY)))
    monkeypatch.setattr("athenaeum.provider.build_llm_client", lambda *a, **k: client)
    args = argparse.Namespace(
        path=knowledge, uid="c-acme", dry_run=False, no_verify=False, json=True
    )
    with record_unbound_writes() as writes:
        assert cmd._cmd_plan(args) == 0
    assert (wiki / "_page_recompiles.jsonl").is_file()
    _assert_bound(writes)


def test_recover_parked_restore_and_resolve_bound(tmp_path: Path) -> None:
    root, mpath, _ = _oversize.TestAC5RecoverParked()._repo(tmp_path)
    base = ["--manifest", str(mpath), "--path", str(root), "--apply"]
    with record_unbound_writes() as writes:
        assert main(["recover-parked", "restore", *base]) == 0
        restored = root / "raw" / "drive" / "note.md"
        assert restored.is_file()
        restored.unlink()  # the librarian consumed it
        assert main(["recover-parked", "resolve", *base]) == 0
    assert (root / "wiki" / "_pending_questions_archive.md").is_file()
    _assert_bound(writes)


def _park(tmp_path: Path, bound: str) -> dict:
    """Park a file, then let go of the store the reader held, so the handler opens its own."""
    from tests.reader_support import reader_over

    reader = reader_over(tmp_path)
    rec = _legacy_park(tmp_path, _NAME, bound, content_reader=reader)
    del reader
    gc.collect()
    return rec


def test_quarantine_requeue_bound(tmp_path: Path) -> None:
    _park(tmp_path, "llm_calls")
    with record_unbound_writes() as writes:
        assert main(["quarantine", "requeue", "--path", str(tmp_path), "--apply"]) == 0
    assert (tmp_path / "raw" / "retros" / _NAME).is_file()
    assert list_pending_quarantine(_kstore(tmp_path / "wiki")) == []
    _assert_bound(writes)


def test_quarantine_release_bound(tmp_path: Path) -> None:
    rec = _park(tmp_path, "bytes")
    argv = ["quarantine", "release", "--id", rec["id"], "--path", str(tmp_path), "--apply"]
    with record_unbound_writes() as writes:
        assert main(argv) == 0
    assert (tmp_path / "raw" / "retros" / _NAME).is_file()
    _assert_bound(writes)


def test_index_registry_out_of_root_uses_export(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    out = tmp_path / "elsewhere" / "registry.json"
    with record_unbound_writes() as writes:
        assert main(["registry", "--path", str(root), "--out", str(out)]) == 0
    assert out.is_file()
    assert not [w for w in writes.from_modules("_cmd_index.py") if w.op == "put"], writes.describe()


def test_test_mcp_scratch_writes_bound() -> None:
    with record_unbound_writes() as writes:
        assert main(["test-mcp"]) == 0
    assert not writes.from_modules("_cmd_query.py"), writes.describe()
