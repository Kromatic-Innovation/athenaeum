# SPDX-License-Identifier: Apache-2.0
"""A merge ``ESCALATE:`` is checked against the two texts it is about (athenaeum#4227).

Synthetic pages and fake backends only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import anthropic as anthropic_mod
import pytest

from athenaeum.librarian import run
from athenaeum.models import EntityAction, EscalationItem, TokenUsage
from athenaeum.tiers import (
    MERGE_SYSTEM,
    MERGE_SYSTEM_FULL,
    MERGE_SYSTEM_FULL_APPEND,
    MERGE_TEMPLATE,
    MERGE_TEMPLATE_FULL,
    MERGE_TEMPLATE_FULL_APPEND,
    attach_contradiction_writeback_copy,
    parse_merge_ops_response,
    parse_tier3_merge,
    parse_tier3_merge_append,
    tier4_escalate,
)
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse fixture behind _store_over)
    _patch_uids,
    _scripted_responder,
    _seed_root,
    _store_over,
)

_PAGE = "# X\n\n- Release branches are cut weekly.\n- Every commit is signed."
_OBSERVATION = "Release branches are never cut."
_PAGE_QUOTE = "PAGE_QUOTE: Release branches are cut weekly."
_NEW_QUOTE = "NEW_QUOTE: Release branches are never cut."
_QUOTED = f"ESCALATE: The release cadence is disputed.\n{_PAGE_QUOTE}\n{_NEW_QUOTE}"

_FAILING = {
    "no-quotes": "ESCALATE: The release cadence is disputed.",
    "page-quote-only": f"ESCALATE: Disputed.\n{_PAGE_QUOTE}",
    "new-quote-only": f"ESCALATE: Disputed.\n{_NEW_QUOTE}",
    "page-quote-invented": f"ESCALATE: Disputed.\nPAGE_QUOTE: Releases are daily.\n{_NEW_QUOTE}",
    "new-quote-invented": f"ESCALATE: Disputed.\n{_PAGE_QUOTE}\nNEW_QUOTE: Releases are daily.",
    "both-from-the-page": (
        f"ESCALATE: Disputed.\n{_PAGE_QUOTE}\nNEW_QUOTE: Every commit is signed."
    ),
    "empty-quotes": "ESCALATE: Disputed.\nPAGE_QUOTE:\nNEW_QUOTE:",
    "swapped": (
        "ESCALATE: Disputed.\nPAGE_QUOTE: Release branches are never cut.\n"
        "NEW_QUOTE: Release branches are cut weekly."
    ),
    "markup-only": f"ESCALATE: Disputed.\nPAGE_QUOTE: ** __\n{_NEW_QUOTE}",
}


def _action(observations: str = _OBSERVATION) -> EntityAction:
    return EntityAction(
        kind="update",
        name="X",
        entity_type="",
        tags=[],
        access="",
        existing_uid="uid12345",
        observations=observations,
    )


def _patch(text: str, usage: TokenUsage) -> Any:
    body, escalation, _ = parse_merge_ops_response(text, _action(), "s/x.md", _PAGE, usage=usage)
    return body, escalation


def _full(text: str, usage: TokenUsage) -> Any:
    return parse_tier3_merge(text, _action(), "s/x.md", _PAGE, usage=usage)


def _append(text: str, usage: TokenUsage) -> Any:
    return parse_tier3_merge_append(text, _action(), "s/x.md", _PAGE, usage=usage)


@pytest.fixture(params=[_patch, _full, _append], ids=["patch", "full", "append"])
def parse(request: pytest.FixtureRequest) -> Any:
    return request.param


def test_a_quoted_conflict_is_queued_as_principled(parse: Any) -> None:
    usage = TokenUsage()

    body, escalation = parse(_QUOTED, usage)

    assert body is None
    assert escalation.conflict_type == "principled"
    assert escalation.description.splitlines()[0] == "The release cadence is disputed."
    assert 'Page says: "Release branches are cut weekly."' in escalation.description
    assert 'Observation says: "Release branches are never cut."' in escalation.description
    assert usage.unverified_escalations == 0


@pytest.mark.parametrize("text", list(_FAILING.values()), ids=list(_FAILING))
def test_an_unquoted_conflict_is_queued_as_unverified_and_counted(parse: Any, text: str) -> None:
    usage = TokenUsage()

    _, escalation = parse(text, usage)

    assert escalation.conflict_type == "principled_unverified"
    assert "Unverified" in escalation.description
    assert "Disputed" in escalation.description or "disputed" in escalation.description
    assert usage.unverified_escalations == 1


def test_quotation_marks_and_emphasis_do_not_fail_a_real_quote(parse: Any) -> None:
    text = (
        "ESCALATE: Disputed.\n"
        'PAGE_QUOTE: "- Release branches are cut **weekly**."\n'
        'NEW_QUOTE: "Release branches are never cut."'
    )

    _, escalation = parse(text, TokenUsage())

    assert escalation.conflict_type == "principled"


@pytest.mark.parametrize("parser", [_patch, _full], ids=["patch", "full"])
def test_a_quoted_separator_does_not_split_the_body(parser: Any) -> None:
    """Only a line that is just ``---`` starts the merged body."""
    text = f"ESCALATE: Disputed --- badly.\n{_PAGE_QUOTE}\n{_NEW_QUOTE}\n---\n# X\n\nMerged."

    body, escalation = parser(text, TokenUsage())

    assert body == "# X\n\nMerged."
    assert escalation.conflict_type == "principled"


@pytest.mark.parametrize(
    "prompt",
    [
        MERGE_SYSTEM,
        MERGE_SYSTEM_FULL,
        MERGE_SYSTEM_FULL_APPEND,
        MERGE_TEMPLATE,
        MERGE_TEMPLATE_FULL,
        MERGE_TEMPLATE_FULL_APPEND,
    ],
    ids=["system", "system-full", "system-append", "user", "user-full", "user-append"],
)
def test_every_merge_prompt_asks_for_both_quotes(prompt: str) -> None:
    assert "PAGE_QUOTE:" in prompt
    assert "NEW_QUOTE:" in prompt


_GENUINE = (
    "ESCALATE: Acme facts disagree.\n"
    "PAGE_QUOTE: Original body line.\n"
    "NEW_QUOTE: Acme Corp conflicting update."
)


@pytest.mark.parametrize("batch_mode", [False, True], ids=["sync", "batch"])
@pytest.mark.parametrize(
    "reply, conflict_type",
    [(_GENUINE, "principled"), ("ESCALATE: Acme facts disagree.", "principled_unverified")],
    ids=["quoted", "unquoted"],
)
def test_both_transports_check_the_quotes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    batch_mode: bool,
    reply: str,
    conflict_type: str,
) -> None:
    def responder(params: dict[str, Any]) -> str:
        if "## Existing page content" in params["messages"][0]["content"]:
            return reply
        return _scripted_responder(params)

    root = _seed_root(tmp_path, "root", ["Acme Corp conflicting update.\n"], with_acme=True)
    _clean_env(monkeypatch)
    client = _FakeClient(responder, allow_sync=not batch_mode)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
    _patch_uids(monkeypatch)
    store = _store_over(root)

    with caplog.at_level("INFO"):
        assert run(raw_store=store, wiki_store=store, store=store, batch_mode=batch_mode) == 0

    pending = (root / "wiki" / "_pending_questions.md").read_text(encoding="utf-8")
    assert f"**Conflict type**: {conflict_type}\n" in pending
    assert "Acme facts disagree." in pending
    assert ("unverified_escalations=1" in caplog.text) is (conflict_type != "principled")


@pytest.mark.parametrize("parser", [_patch, _full], ids=["patch", "full"])
def test_quote_lines_below_the_separator_do_not_reach_the_page(parser: Any) -> None:
    text = f"ESCALATE: Disputed.\n---\n{_PAGE_QUOTE}\n{_NEW_QUOTE}\n# X\n\nMerged."

    body, escalation = parser(text, TokenUsage())

    assert body == "# X\n\nMerged."
    assert escalation.conflict_type == "principled"


@pytest.mark.parametrize(
    "quote",
    ["Releases are weekly and signed.", "Releases are weekly[^1] and signed.[^2]"],
    ids=["without-markers", "with-markers"],
)
def test_a_footnoted_line_can_be_quoted_with_or_without_its_markers(quote: str) -> None:
    page = "- Releases are weekly[^1] and signed.[^2]\n\n[^1]: a\n[^2]: b"
    text = f"ESCALATE: Disputed.\nPAGE_QUOTE: {quote}\n{_NEW_QUOTE}"

    escalation = parse_tier3_merge_append(text, _action(), "s/x.md", page)[1]

    assert escalation.conflict_type == "principled"


@pytest.mark.parametrize(
    "conflict_type, kept_whole",
    [("principled", False), ("principled_unverified", True)],
)
def test_an_unverified_item_keeps_the_whole_observation(
    tmp_path: Path, conflict_type: str, kept_whole: bool
) -> None:
    observations = "A long observation. " * 300 + "The last sentence."
    store = MagicMock()
    store.directory.return_value = tmp_path
    escalation = EscalationItem(
        raw_ref="s/x.md", entity_name="X", conflict_type=conflict_type, description="d"
    )

    attach_contradiction_writeback_copy(
        escalation,
        existing_path=tmp_path / "x.md",
        store=store,
        observations=observations,
        existing_body="body",
    )
    pending = tmp_path / "_pending_questions.md"
    tier4_escalate([escalation], pending)

    assert ("The last sentence." in pending.read_text(encoding="utf-8")) is kept_whole
