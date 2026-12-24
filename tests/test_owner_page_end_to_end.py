# SPDX-License-Identifier: Apache-2.0
"""End to end: the owner page on a fresh install (athenaeum#2655).

A fresh knowledge root is initialised through the real CLI, the owner is set
through ``athenaeum owner set``, and the librarian compiles a first-person
preference through the LLM tiers driven by a stub backend (no network, no API
key). Recall in a fresh call then returns the fact from the owner page. With
no owner set, the same fact is visible in the drop ledger instead.

The fact is a communication-style preference: the shipped observation filter
lists preferences under "Always Capture" (food would be "Capture When
Reinforced" and is expected to be dropped on a single mention).
All fixtures are synthetic.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum.cli import main
from athenaeum.config import resolve_owner
from athenaeum.drops import DROP_STAGE_CLASSIFY, iter_drops
from athenaeum.mcp_server import recall_search
from athenaeum.models import parse_frontmatter
from athenaeum.storage import facade_for, load_config
from tests.store_support import wiki_store

OWNER_NAME = "Riley Quill"
FACT_TEXT = "I prefer terse bullet-point status updates over long prose."
FACT_LINE = "- Prefers terse bullet-point status updates over long prose."
RAW_NAME = "20261101T120000Z-aabbccdd.md"


class _StubBackend:
    """Stands in for the Anthropic client; replies by prompt, offline."""

    def __init__(self, owner_uid: str | None) -> None:
        self.owner_uid = owner_uid
        self.calls: list[str] = []
        self.messages = self

    def create(self, **kwargs: Any) -> Any:
        prompt = json.dumps(kwargs.get("messages", ""))
        self.calls.append(prompt)
        if "<existing_page>" in prompt:
            text = _merge_reply()  # tier-3 merge of the owner page
        elif self.owner_uid and f"{self.owner_uid}: {OWNER_NAME} (owner)" in prompt:
            text = json.dumps(  # tier-2 classify, owner offered as a candidate
                [
                    {
                        "candidate_uid": self.owner_uid,
                        "observations": "Preference: terse bullet-point status updates.",
                    }
                ]
            )
        elif "Fields to determine" in prompt:
            text = "{}"  # validity-window extraction: nothing to report
        else:
            text = "[]"  # classify with no owner: no entity worth a page
        response = MagicMock()
        response.content = [MagicMock(text=text)]
        response.stop_reason = "end_turn"
        return response


def _merge_reply() -> str:
    return json.dumps(
        {
            "ops": [{"op": "append_section", "text": "## Preferences\n\n" + FACT_LINE}],
            "adds_new_claim": True,
        }
    )


def _install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, with_owner: bool):
    import anthropic as anthropic_mod

    knowledge = tmp_path / "knowledge"
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    assert main(["init", "--path", str(knowledge)]) == 0
    owner_uid: str | None = None
    if with_owner:
        assert main(["owner", "set", "--name", OWNER_NAME, "--path", str(knowledge)]) == 0
        owner = resolve_owner(load_config(knowledge))
        assert owner is not None
        owner_uid = owner["uid"]
    sessions = knowledge / "raw" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / RAW_NAME).write_text(FACT_TEXT + "\n", encoding="utf-8")
    # Commit the raw file so the librarian's cleanliness checks see a settled tree.
    subprocess.run(["git", "add", "-A"], cwd=knowledge, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "seed raw"], cwd=knowledge, check=True, capture_output=True
    )
    backend = _StubBackend(owner_uid)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: backend)
    return knowledge, cache, owner_uid, backend


def _compile(knowledge: Path) -> None:
    from athenaeum.librarian import run

    store = facade_for(knowledge)
    run(raw_store=store, wiki_store=store, store=store)


def test_owner_preference_compiles_and_recall_returns_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    knowledge, cache, owner_uid, backend = _install(tmp_path, monkeypatch, with_owner=True)
    assert owner_uid is not None

    _compile(knowledge)

    pages = sorted((knowledge / "wiki").glob(f"{owner_uid}-*.md"))
    assert len(pages) == 1
    text = pages[0].read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    assert meta["access"] == "personal"
    assert FACT_LINE in body
    assert iter_drops(facade_for(knowledge)) == []

    # A fresh reindex and a fresh recall call, as a new session would do.
    assert (
        main(["reindex", "--path", str(knowledge), "--cache-dir", str(cache), "--backend", "fts5"])
        == 0
    )
    output = recall_search(
        wiki_store(knowledge / "wiki"),
        "terse bullet-point status updates",
        top_k=5,
        search_backend="fts5",
        cache_dir=cache,
    )
    assert OWNER_NAME in output
    assert "terse bullet-point status updates" in output


def test_without_an_owner_the_same_fact_lands_in_the_drop_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    knowledge, cache, _, _ = _install(tmp_path, monkeypatch, with_owner=False)

    _compile(knowledge)

    rows = iter_drops(facade_for(knowledge))
    assert len(rows) == 1
    assert rows[0].stage == DROP_STAGE_CLASSIFY
    assert rows[0].raw_ref == f"sessions/{RAW_NAME}"
    assert "terse bullet-point" in rows[0].excerpt
    # Nothing compiled onto any page.
    assert not [p for p in (knowledge / "wiki").glob("*.md") if not p.name.startswith("_")]


def _race_on_owner_page(monkeypatch: pytest.MonkeyPatch, race: Any, times: int) -> None:
    """Run *race* before each of the first *times* page writes, after the read."""
    import athenaeum.owner_page as module

    real_dir_view = module.dir_view
    left = [times]

    class _Files:
        def __init__(self, real: Any) -> None:
            self._real = real

        def __getattr__(self, name: str) -> Any:
            return getattr(self._real, name)

        def put(self, name: str, data: bytes, **kw: Any) -> str:
            if left[0] > 0:
                left[0] -= 1
                race()
            return self._real.put(name, data, **kw)

    def racing(root: Any, **kw: Any) -> Any:
        view = real_dir_view(root, **kw)

        class _View:
            files = _Files(view.files)
            pages = view.pages

            def ensure_dir(self, *a: Any) -> bool:
                return view.ensure_dir(*a)

        return _View()

    monkeypatch.setattr(module, "dir_view", racing)


def test_alias_update_replans_when_the_page_changes_under_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.owner_page import set_owner

    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    store = facade_for(knowledge)
    first = set_owner(store, OWNER_NAME)
    page = first.page_path

    def race() -> None:
        meta, body = parse_frontmatter(page.read_text(encoding="utf-8"))
        meta["aliases"] = ["Added Meanwhile"]
        from athenaeum.models import render_frontmatter

        page.write_text(render_frontmatter(meta) + "\n" + body, encoding="utf-8")

    _race_on_owner_page(monkeypatch, race, times=1)
    from athenaeum.store_decisions import open_store_scope

    # The first call opened the store (writing its marker): the page is store content now,
    # so the update runs under the store, as `athenaeum owner set` does (athenaeum#3646).
    with open_store_scope(knowledge):
        second = set_owner(store, OWNER_NAME, ["Rye Quill"])

    meta, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
    assert second.page_aliases_added == ["Rye Quill"]
    assert meta["aliases"] == ["Added Meanwhile", "Rye Quill"]  # nothing was replayed over it


def test_a_page_created_under_the_lookup_is_updated_not_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import owner_page

    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    real_find = owner_page._find_page
    calls = [0]

    def find_then_appear(store: object, uid: str) -> Path | None:
        calls[0] += 1
        found = real_find(store, uid)
        if calls[0] == 1:
            # Another run creates the page just after this one found none.
            other = owner_page.WikiEntity(
                uid=uid, type="person", name=OWNER_NAME, access="personal", body="# Riley\n"
            )
            (knowledge / "wiki" / other.filename).write_text(other.render(), encoding="utf-8")
        return found

    monkeypatch.setattr(owner_page, "_find_page", find_then_appear)
    # Pin the uid so both runs agree on the page name.
    monkeypatch.setattr(owner_page, "generate_uid", lambda: "aabbccdd")
    result = owner_page.set_owner(facade_for(knowledge), OWNER_NAME, ["Rye Quill"])

    assert result.page_created is False
    assert result.page_aliases_added == ["Rye Quill"]
    pages = [p for p in (knowledge / "wiki").glob("*.md")]
    assert len(pages) == 1
    assert "# Riley" in pages[0].read_text(encoding="utf-8")
