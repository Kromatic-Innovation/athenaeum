# SPDX-License-Identifier: Apache-2.0
"""The corrections and receipts family takes a store (athenaeum#3905, plan athenaeum#3275).

A converted function takes ``store`` where it took a root path, still accepts the old
keyword (``wiki_root=`` / ``knowledge_root=``), and refuses both together.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.corrections import load_registry
from athenaeum.receipt_sealers import iter_months, seals_dir
from athenaeum.transcript_receipts import (
    RECEIPTS_DIRNAME,
    ledger_dir,
    list_ledger_names,
    read_ledger_bytes,
)


def test_wiki_family_reads_through_a_store(store: Any, tmp_path: Path) -> None:
    ledger = tmp_path / "wiki" / RECEIPTS_DIRNAME
    ledger.mkdir(parents=True)
    (ledger / "2026-01.jsonl").write_bytes(b"{}\n")

    assert ledger_dir(store) == ledger
    assert read_ledger_bytes(store, f"{RECEIPTS_DIRNAME}/2026-01.jsonl") == b"{}\n"
    assert list_ledger_names(store, RECEIPTS_DIRNAME) == [f"{RECEIPTS_DIRNAME}/2026-01.jsonl"]
    assert list(iter_months(store)) == ["2026-01"]


def test_wiki_family_keeps_the_old_keyword(store: Any, tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    assert ledger_dir(wiki_root=wiki) == ledger_dir(store)
    assert seals_dir(wiki_root=wiki) == seals_dir(store)


def test_wiki_family_refuses_a_store_and_the_keyword_together(store: Any, tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="not both"):
        ledger_dir(store, wiki_root=tmp_path / "wiki")


def test_wiki_family_refuses_no_store_at_all() -> None:
    with pytest.raises(TypeError, match="a store is required"):
        ledger_dir()


def test_load_registry_takes_a_store_or_the_old_keyword(store: Any, tmp_path: Path) -> None:
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"e1": {"name": "Ada"}}}), encoding="utf-8"
    )
    assert load_registry(store) == {"e1": {"name": "Ada"}}
    assert load_registry(knowledge_root=tmp_path) == {"e1": {"name": "Ada"}}
    with pytest.raises(TypeError, match="not both"):
        load_registry(store, knowledge_root=tmp_path)
