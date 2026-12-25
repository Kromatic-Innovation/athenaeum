# SPDX-License-Identifier: Apache-2.0
"""A merge must never cut a page down to a fragment of itself (both transports)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import pii_attribution
from athenaeum.footnote_markers import merge_drops_most_of_page
from athenaeum.librarian import run
from athenaeum.models import EntityAction, parse_frontmatter
from athenaeum.resolutions import propose_freetext_source_edits
from athenaeum.tiers import refuse_merge_that_drops_page, tier3_merge, tier3_merge_full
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
    assert "**Compiled page**: acme1234-acme-corp.md\n" in queue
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


PROSE = "A sentence about the widgets. " * 9  # about 270 characters
NOTES = "".join(f"\n[^{i}]: a long source line kept for the record, number {i}" for i in range(20))


@pytest.mark.parametrize(
    "old, new, refused",
    [
        (BODY, BODY[: int(len(BODY) * 0.4)], True),
        (BODY, BODY[: int(len(BODY) * 0.6)], False),
        (PROSE, "One line.", True),
        (PROSE + "\n" + NOTES, "One line.\n" + NOTES, True),
        (PROSE + "\n" + NOTES, PROSE, False),
    ],
    ids=["to-40-percent", "to-60-percent", "short-page", "footnotes-stay", "footnotes-go"],
)
def test_what_counts_as_losing_most_of_a_page(old: str, new: str, refused: bool) -> None:
    assert merge_drops_most_of_page(old, new) is refused


def test_frontmatter_does_not_count_as_page_text() -> None:
    head = "---\nname: Acme\n" + "".join(f"key{i}: value\n" for i in range(200)) + "---\n"

    escalation = refuse_merge_that_drops_page(
        head + PROSE,
        head + "One line.",
        source_ref="r",
        source_text="s",
        page_name="acme.md",
    )

    assert escalation is not None


def test_full_page_escalation_keeps_a_long_reply_that_is_not_the_page() -> None:
    prose = "I could not settle this and will explain at length why. " * 60
    reply = f"ESCALATE: the facts disagree\n---\n{prose}"

    body, escalation = tier3_merge_full(_action(), BODY, "sessions/raw.md", _client(reply))

    assert body is None
    assert prose.strip() in escalation.conflicting_claims


@pytest.mark.parametrize("merge", [tier3_merge, tier3_merge_full], ids=["patch", "full"])
def test_contact_details_in_kept_text_are_scrubbed(
    tmp_path: Path, open_test_store: Any, merge: Any
) -> None:
    context = pii_attribution.build_attribution_context(
        open_test_store(tmp_path / "knowledge"), {"storage": {"mapping": {"pii": "excluded"}}}
    )
    reply = (
        "ESCALATE: the facts disagree\n---\n# Acme Corp\n\n"
        "Reach Dana at dana.quill@example.org about widgets."
    )

    _, escalation = merge(
        _action(), BODY, "sessions/raw.md", _client(reply), attribution_context=context
    )

    assert "about widgets" in escalation.conflicting_claims
    assert "dana.quill@example.org" not in escalation.conflicting_claims


@pytest.mark.parametrize(
    "new_body, accepted",
    [("", False), ("Short.", False), (PROSE.replace("widgets", "gadgets"), True)],
    ids=["emptied", "a-fragment", "an-edit"],
)
def test_an_answer_edit_cannot_drop_most_of_a_page(
    tmp_path: Path, new_body: str, accepted: bool
) -> None:
    page = tmp_path / "page.md"
    reply = json.dumps({"edits": [{"path": str(page), "changed": True, "new_body": new_body}]})

    edits = propose_freetext_source_edits("Use gadgets.", [(page, PROSE)], [], _client(reply))

    assert (page in edits) is accepted
