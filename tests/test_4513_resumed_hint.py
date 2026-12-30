# SPDX-License-Identifier: Apache-2.0
"""A resumed batch collect sends the requests an uninterrupted run sends (athenaeum#4513).

Every name is invented.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch_state, person_hints
from athenaeum.batch import collect_pending_batches, process_batch_run
from athenaeum.librarian import discover_raw_files
from athenaeum.models import TokenUsage
from athenaeum.person_registry import PersonRegistry
from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL
from tests.store_support import wiki_index
from tests.test_batch_mode import (
    FALLBACK_ACCESS,
    FALLBACK_TAGS,
    FALLBACK_TYPES,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse fixture for _store_over)
    _seed_root,
    _store_over,
)

#: "Alex Longname" is offered as a hint; with the cap at one, "Robin Placeholder"
#: is matched by name only; "Acme Corp" is a matched company.
NOTE = "Then Alex Longname met Robin Placeholder at Acme Corp. Alex Longname left.\n"


def _page(wiki: Path, uid: str, name: str) -> None:
    (wiki / f"{uid}.md").write_text(
        f"---\nuid: {uid}\ntype: person\nname: {name}\naccess: internal\n---\n\nBody of {name}.\n",
        encoding="utf-8",
    )


def _requests(
    tmp_path: Path,
    content_reader: Any,
    *,
    resumed: bool,
    registry: bool = True,
    claims: list[dict[str, str]] | None = None,
    note: str = NOTE,
    config: dict[str, Any] | None = None,
    created_after_submit: str = "",
    batches: list[list[dict[str, Any]]] | None = None,
    handle_work: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The params of every batched request one note costs."""
    root = _seed_root(tmp_path, "resumed" if resumed else "one", [note], with_acme=True)
    _page(root / "wiki", "aaaa0001", "Alex Longname")
    _page(root / "wiki", "aaaa0002", "Robin Placeholder")
    cache = tmp_path / f"{root.name}-cache"
    cache.mkdir()

    def answer(params: dict[str, Any]) -> str:
        if params["model"] == DEFAULT_CLASSIFY_MODEL:
            return json.dumps(claims or [])
        return json.dumps({"ops": [], "escalations": []})

    client = _FakeClient(answer, allow_sync=False, never_end=resumed)
    common: dict[str, Any] = {
        "usage": TokenUsage(),
        "config": config,
        "max_api_calls": 100,
        "sleep": lambda seconds: None,
        "cache_dir": cache,
        "person_registry": PersonRegistry(root / "wiki") if registry else None,
    }
    args = (_store_over(root), client, FALLBACK_TYPES, FALLBACK_TAGS, FALLBACK_ACCESS)
    first = process_batch_run(
        discover_raw_files(_store_over(root), reader=content_reader),
        wiki_index(root / "wiki", reader=content_reader),
        *args,
        deadline=time.monotonic() - 1 if resumed else None,
        **common,
    )
    if resumed:
        assert first.in_flight_refs
        client.batches._never_end = False
        if handle_work is not None:
            (handle,) = batch_state.load(cache).values()
            batch_state._save(cache, {handle.batch_id: replace(handle, work=handle_work)})
        if created_after_submit:
            _page(root / "wiki", "aaaa0003", created_after_submit)
            common["person_registry"] = PersonRegistry(root / "wiki")
        collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader), *args, **common
        )
    if batches is not None:
        batches.extend(client.batches.submitted)
    return [r["params"] for batch in client.batches.submitted for r in batch]


def _merged_pages(requests: list[dict[str, Any]]) -> set[str]:
    merges = [
        str(r["messages"][0]["content"])
        for r in requests
        if "## Existing page content" in str(r["messages"][0]["content"])
    ]
    return {
        name
        for name in ("Alex Longname", "Robin Placeholder", "Acme Corp")
        for text in merges
        if f"Body of {name}." in text or (name == "Acme Corp" and "Original body line." in text)
    }


@pytest.fixture
def one_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(person_hints, "PERSON_HINT_MAX_CANDIDATES", 1)


def test_a_resumed_collect_sends_the_same_requests(
    tmp_path: Path, content_reader, one_hint: None
) -> None:
    one = _requests(tmp_path, content_reader, resumed=False)
    resumed = _requests(tmp_path, content_reader, resumed=True)

    assert "Alex Longname" not in _merged_pages(one)
    assert "Acme Corp" in _merged_pages(one)
    assert resumed == one


def test_without_a_registry_nothing_changes(tmp_path: Path, content_reader) -> None:
    one = _requests(tmp_path, content_reader, resumed=False, registry=False)
    resumed = _requests(tmp_path, content_reader, resumed=True, registry=False)

    assert _merged_pages(one) == {"Alex Longname", "Robin Placeholder", "Acme Corp"}
    assert resumed == one


def test_a_page_the_classify_result_names_is_still_merged(
    tmp_path: Path, content_reader, one_hint: None
) -> None:
    claims = [{"candidate_uid": "aaaa0001", "observations": "Alex Longname left."}]
    one = _requests(tmp_path, content_reader, resumed=False, claims=claims)
    resumed = _requests(tmp_path, content_reader, resumed=True, claims=claims)

    assert "Alex Longname" in _merged_pages(one)
    assert resumed == one


def test_a_configured_owner_without_a_registry(tmp_path: Path, content_reader) -> None:
    kwargs: dict[str, Any] = {
        "registry": False,
        "note": "Then Alex Longname spoke. Alex Longname left.\n",
        "config": {"owner": {"uid": "aaaa0001"}},
    }
    one_batches: list[list[dict[str, Any]]] = []
    resumed_batches: list[list[dict[str, Any]]] = []
    one = _requests(tmp_path, content_reader, resumed=False, batches=one_batches, **kwargs)
    resumed = _requests(
        tmp_path, content_reader, resumed=True, batches=resumed_batches, **kwargs
    )

    assert (len(one_batches), len(resumed_batches)) == (1, 1)
    assert resumed == one
    assert _merged_pages(resumed) == set()
    page = tmp_path / "resumed" / "wiki" / "aaaa0001.md"
    assert page.read_text(encoding="utf-8").endswith("---\n\nBody of Alex Longname.\n")


def test_a_person_page_created_after_the_submit_is_matched(
    tmp_path: Path, content_reader
) -> None:
    """The classifier was never offered it, so it is not taken for a hint."""
    requests = _requests(
        tmp_path,
        content_reader,
        resumed=True,
        note="Then Alex Longname met Dana Newcomer. Dana Newcomer left.\n",
        created_after_submit="Dana Newcomer",
    )

    assert _merged_pages(requests) == set()  # "Dana Newcomer" is not in its list
    merges = [
        text
        for r in requests
        if "## Existing page content" in (text := str(r["messages"][0]["content"]))
    ]
    assert any("Body of Dana Newcomer." in text for text in merges)
    assert not any("Body of Alex Longname." in text for text in merges)


@pytest.mark.parametrize(
    "hinted", [["aaaa0001"], "aaaa0001", {"t2-0": 7}, {"t2-0": "aaaa0001"}, {"t2-0": [7]}]
)
def test_an_unreadable_hint_record_falls_back(
    tmp_path: Path, content_reader, hinted: Any
) -> None:
    requests = _requests(
        tmp_path, content_reader, resumed=True, handle_work={"hinted": hinted}
    )

    assert _merged_pages(requests) == {"Acme Corp"}
