# SPDX-License-Identifier: Apache-2.0
"""The page recompile and page structure family takes a store (athenaeum#3908, plan athenaeum#3275).

A converted function takes ``store`` where it took ``wiki_root``, still accepts the old
keyword, refuses both together, and resolves a plain wiki directory with no store open.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.page_recompile_plan import (
    PAGE_RECOMPILE_LEDGER_FILENAME,
    default_page_recompile_ledger_path,
    read_page_recompile_ledger,
)
from athenaeum.page_recompile_queue import list_pending_page_recompile_plans
from athenaeum.page_relations import count_one_sided_relations, resolve_page_meta_by_uid
from athenaeum.storage import resolve_store_arg


def test_ledger_path_follows_a_store_or_the_old_keyword(store: Any, tmp_path: Path) -> None:
    expected = tmp_path / "wiki" / PAGE_RECOMPILE_LEDGER_FILENAME
    assert default_page_recompile_ledger_path(store) == expected
    assert default_page_recompile_ledger_path(wiki_root=tmp_path / "wiki") == expected


def test_a_plain_wiki_directory_with_no_store_open_still_resolves(tmp_path: Path) -> None:
    wiki = tmp_path / "plain-wiki"
    wiki.mkdir()
    assert default_page_recompile_ledger_path(wiki) == wiki / PAGE_RECOMPILE_LEDGER_FILENAME
    assert read_page_recompile_ledger(wiki) == []
    assert list_pending_page_recompile_plans(wiki) == []
    assert count_one_sided_relations(resolve_store_arg(wiki, "wiki_root").store) == 0


def test_refuses_a_store_and_the_keyword_together(store: Any, tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="not both"):
        default_page_recompile_ledger_path(store, wiki_root=tmp_path / "wiki")


def test_refuses_no_store_at_all() -> None:
    with pytest.raises(TypeError, match="a store is required"):
        default_page_recompile_ledger_path()


def test_a_never_raising_lookup_degrades_to_none_on_a_seam_refusal(
    store: Any, tmp_path: Path
) -> None:
    assert resolve_page_meta_by_uid(store, "abc12345") is None
    assert resolve_page_meta_by_uid(store, "abc12345", location="no-such-location") is None
    assert resolve_page_meta_by_uid(None, "abc12345") is None


def test_an_explicit_ledger_path_never_reaches_the_seam(store: Any, tmp_path: Path) -> None:
    """A ``ledger_path`` inside a store location is read as given, with no store resolved."""
    from athenaeum.page_recompile_plan import find_plan_record

    inside = tmp_path / "wiki" / "kb" / "ledger.jsonl"
    inside.parent.mkdir(parents=True)
    inside.write_text('{"kind": "plan", "id": "p1"}\n', encoding="utf-8")
    odd_root = tmp_path / "wiki" / "kb"  # inside the store's wiki, but not its root

    assert read_page_recompile_ledger(odd_root, ledger_path=inside) == [
        {"kind": "plan", "id": "p1"}
    ]
    assert find_plan_record("p1", odd_root, ledger_path=inside) == {"kind": "plan", "id": "p1"}
