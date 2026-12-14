# SPDX-License-Identifier: Apache-2.0
"""The corrections and receipts family takes a store (athenaeum#3905, plan athenaeum#3275).

A converted function takes ``store`` where it took a root path, still accepts the old
keyword (``wiki_root=`` / ``knowledge_root=``), and refuses both together.
"""

from __future__ import annotations

import gc
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.corrections import load_registry, retire_batch
from athenaeum.receipt_sealers import iter_months, seals_dir
from athenaeum.storage import open_store
from athenaeum.transcript_receipts import RECEIPTS_DIRNAME
from tests.test_3178_raw_screen_hold import (  # noqa: F401  (_env is the autouse fixture)
    RAW_REL,
    ROUTED,
    _all_history,
    _cfg,
    _env,
    _git,
    _kb,
    _put_raw,
)


def test_wiki_family_reads_through_a_store(store: Any, tmp_path: Path) -> None:
    ledger = tmp_path / "wiki" / RECEIPTS_DIRNAME
    ledger.mkdir(parents=True)
    (ledger / "2026-01.jsonl").write_bytes(b"{}\n")

    assert seals_dir(store) == ledger / "_seals"
    assert list(iter_months(store)) == ["2026-01"]


def test_wiki_family_keeps_the_old_keyword(store: Any, tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    assert seals_dir(wiki_root=wiki) == seals_dir(store)


def test_wiki_family_refuses_a_store_and_the_keyword_together(store: Any, tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="not both"):
        seals_dir(store, wiki_root=tmp_path / "wiki")


def test_wiki_family_refuses_no_store_at_all() -> None:
    with pytest.raises(TypeError, match="a store is required"):
        seals_dir()


def test_load_registry_takes_a_store_or_the_old_keyword(store: Any, tmp_path: Path) -> None:
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"e1": {"name": "Ada"}}}), encoding="utf-8"
    )
    assert load_registry(store) == {"e1": {"name": "Ada"}}
    assert load_registry(knowledge_root=tmp_path) == {"e1": {"name": "Ada"}}
    with pytest.raises(TypeError, match="not both"):
        load_registry(store, knowledge_root=tmp_path)


def test_retiring_a_screenable_held_batch_with_no_store_open_adopts_and_commits_it(
    tmp_path: Path,
) -> None:
    """The held batch is adopted through the store ``retire_batch`` opens, so its
    provenance snapshot is committed, as when a store is already open."""
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    batch = _put_raw(kb, f"---\ntype: note\n---\nMail {ROUTED}.\n")
    assert open_store(cfg, kb).snapshot("snap") is None  # held: not committable
    gc.collect()

    assert retire_batch(kb, batch) is True

    assert not batch.exists()
    assert _git(kb, "log", "--all", "--format=%H", "--", RAW_REL).split()  # snapshot landed
    assert ROUTED not in _all_history(kb)
