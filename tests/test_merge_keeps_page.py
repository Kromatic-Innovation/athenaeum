# SPDX-License-Identifier: Apache-2.0
"""A merge must never cut a page down to a fragment of itself (both transports)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum.librarian import run
from athenaeum.models import EntityAction, parse_frontmatter
from athenaeum.tiers import tier3_merge, tier3_merge_full
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401 -- autouse fixture, closes the opened stores
    _patch_uids,
    _scripted_responder,
    _seed_root,
    _store_over,
)

BODY = "# Acme Corp\n\n" + "\n\n".join(
    f"## Part {i}\n\nWidget fact number {i} about the company." for i in range(60)
)
NOTE = "Acme Corp conflicting update about widget fact 3.\n"
PAGE = "wiki/acme1234-acme-corp.md"


def _run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str, *, batch: bool
) -> tuple[str, str]:
    """Compile one note against a long page; return (page body, queue text)."""
    root = _seed_root(tmp_path, "root", [NOTE], with_acme=True)
    page = root / PAGE
    head = page.read_text(encoding="utf-8").split("# Acme Corp")[0]
    page.write_text(head + BODY + "\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-q", "-m", "long page", PAGE], cwd=root, check=True)

    def responder(params: dict[str, Any]) -> str:
        if "## Existing page content" in params["messages"][0]["content"]:
            return reply
        return _scripted_responder(params)

    client = _FakeClient(responder, allow_sync=not batch)
    _clean_env(monkeypatch)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
    _patch_uids(monkeypatch)
    store = _store_over(root)
    assert run(raw_store=store, wiki_store=store, store=store, batch_mode=batch) == 0
    pending = root / "wiki" / "_pending_questions.md"
    queue = pending.read_text(encoding="utf-8") if pending.exists() else ""
    return parse_frontmatter(page.read_text(encoding="utf-8"))[1], queue


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize(
    "tail",
    [
        "# Acme Corp\n\nOnly this one line came back.",
        "(No merged body: needs human review.)",
        '{"ops": [], "note": "needs human review"}',
    ],
    ids=["short-page", "no-body-note", "json"],
)
def test_escalation_text_never_replaces_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail: str, batch: bool
) -> None:
    reply = f"ESCALATE: the two widget facts disagree\n---\n{tail}"
    body, queue = _run(tmp_path, monkeypatch, reply, batch=batch)

    assert body.strip() == BODY
    assert "the two widget facts disagree" in queue
    assert tail in queue


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_merge_that_drops_most_of_the_page_is_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    ops = [{"op": "replace", "anchor": BODY, "text": "# Acme Corp\n\nAll gone."}]
    body, queue = _run(tmp_path, monkeypatch, json.dumps({"ops": ops}), batch=batch)

    assert body.strip() == BODY
    assert "was not written" in queue
    assert "All gone." in queue
    assert NOTE.strip() in queue  # the raw is consumed, so the block keeps it


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_ordinary_merge_is_still_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    ops = [{"op": "append_section", "text": "A new widget fact."}]
    body, queue = _run(tmp_path, monkeypatch, json.dumps({"ops": ops}), batch=batch)

    assert "A new widget fact." in body
    assert "was not written" not in queue


def _action() -> EntityAction:
    return EntityAction(
        kind="update",
        name="Acme Corp",
        entity_type="company",
        tags=[],
        access="",
        existing_uid="acme1234",
        observations="A conflicting widget fact.",
    )


@pytest.mark.parametrize(
    "tail",
    ["# Acme Corp\n\nOne line.", "(No merged body: needs human review.)"],
    ids=["short-page", "not-a-page"],
)
def test_full_page_escalation_keeps_a_short_body_out_of_the_page(tail: str) -> None:
    reply = f"ADDS_NEW_CLAIM: true\nESCALATE: the facts disagree\n---\n{tail}"
    body, escalation = tier3_merge_full(_action(), BODY, "sessions/raw.md", _client(reply))

    assert body is None
    assert escalation is not None
    assert tail in escalation.conflicting_claims


def test_patch_escalation_on_a_short_page_yields_no_body() -> None:
    reply = "ESCALATE: the facts disagree\n---\n# Acme Corp\n\nRewritten."
    body, escalation = tier3_merge(_action(), "# Acme Corp\n\nOld.", "ref", _client(reply))

    assert body is None
    assert escalation is not None
    assert "Rewritten." in escalation.conflicting_claims


def _client(reply: str) -> _FakeClient:
    return _FakeClient(lambda params: reply)
