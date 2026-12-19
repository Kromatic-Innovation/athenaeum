# SPDX-License-Identifier: Apache-2.0
"""The page recompile and page structure family takes a store (athenaeum#3908, plan athenaeum#3275).

A converted function takes ``store`` where it took ``wiki_root``. The old keyword is gone
(wave 2, athenaeum#3919), and a detached store over a plain wiki directory, with no store
open, still resolves.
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


def test_ledger_path_follows_the_store(store: Any, tmp_path: Path) -> None:
    expected = tmp_path / "wiki" / PAGE_RECOMPILE_LEDGER_FILENAME
    assert default_page_recompile_ledger_path(store) == expected


def test_a_plain_wiki_directory_with_no_store_open_still_resolves(tmp_path: Path) -> None:
    wiki = tmp_path / "plain-wiki"
    wiki.mkdir()
    detached = resolve_store_arg(wiki, "wiki_root").store
    assert default_page_recompile_ledger_path(detached) == wiki / PAGE_RECOMPILE_LEDGER_FILENAME
    assert read_page_recompile_ledger(detached) == []
    assert list_pending_page_recompile_plans(detached) == []
    assert count_one_sided_relations(detached) == 0


def test_the_old_keyword_is_gone(store: Any, tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="wiki_root"):
        default_page_recompile_ledger_path(store, wiki_root=tmp_path / "wiki")  # type: ignore[call-arg]


def test_refuses_no_store_at_all() -> None:
    with pytest.raises(TypeError):
        default_page_recompile_ledger_path()  # type: ignore[call-arg]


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

    assert read_page_recompile_ledger(store, ledger_path=inside) == [
        {"kind": "plan", "id": "p1"}
    ]
    assert find_plan_record("p1", store, ledger_path=inside) == {"kind": "plan", "id": "p1"}
