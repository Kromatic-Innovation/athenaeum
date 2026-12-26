# SPDX-License-Identifier: Apache-2.0
"""A merge ``ESCALATE:`` is checked against the two texts it is about (athenaeum#4227).

Synthetic pages and fake backends only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import anthropic as anthropic_mod
import pytest

from athenaeum.answers import parse_pending_questions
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
from tests.store_support import queue_store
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
    "single-letters": "ESCALATE: Disputed.\nPAGE_QUOTE: e\nNEW_QUOTE: a",
    "punctuation": "ESCALATE: Disputed.\nPAGE_QUOTE: .\nNEW_QUOTE: a",
    "short-part-of-a-line": "ESCALATE: Disputed.\nPAGE_QUOTE: Release\nNEW_QUOTE: never cut",
    "broken-words": "ESCALATE: Disputed.\nPAGE_QUOTE: elease branches are cu\n" + _NEW_QUOTE,
    "one-invented-line": (
        f"ESCALATE: Disputed.\n{_PAGE_QUOTE}\nReleases are daily.\n{_NEW_QUOTE}"
    ),
}

#: The description each failing reply is queued with: its first line, then the
#: quote lines it gave, then the note.
_UNVERIFIED_NOTE = (
    "(Unverified: the model did not quote a passage from both the page and the new observation.)"
)
_CUT = 'Page says: "Release branches are cut weekly."'
_NEVER = 'Observation says: "Release branches are never cut."'
_QUEUED_AS = {
    "no-quotes": ["The release cadence is disputed."],
    "page-quote-only": ["Disputed.", _CUT],
    "new-quote-only": ["Disputed.", _NEVER],
    "page-quote-invented": ["Disputed.", 'Page says: "Releases are daily."', _NEVER],
    "new-quote-invented": ["Disputed.", _CUT, 'Observation says: "Releases are daily."'],
    "both-from-the-page": ["Disputed.", _CUT, 'Observation says: "Every commit is signed."'],
    "empty-quotes": ["Disputed."],
    "swapped": [
        "Disputed.",
        'Page says: "Release branches are never cut."',
        'Observation says: "Release branches are cut weekly."',
    ],
    "markup-only": ["Disputed.", 'Page says: "** __"', _NEVER],
    "single-letters": ["Disputed.", 'Page says: "e"', 'Observation says: "a"'],
    "punctuation": ["Disputed.", 'Page says: "."', 'Observation says: "a"'],
    "short-part-of-a-line": ["Disputed.", 'Page says: "Release"', 'Observation says: "never cut"'],
    "broken-words": ["Disputed.", 'Page says: "elease branches are cu"', _NEVER],
    "one-invented-line": [
        "Disputed.",
        'Page says: "Release branches are cut weekly. / Releases are daily."',
        _NEVER,
    ],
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


@pytest.mark.parametrize("case", list(_FAILING))
def test_an_unquoted_conflict_is_queued_as_unverified_and_counted(parse: Any, case: str) -> None:
    usage = TokenUsage()

    _, escalation = parse(_FAILING[case], usage)

    assert escalation.conflict_type == "principled_unverified"
    assert escalation.description == "\n".join([*_QUEUED_AS[case], _UNVERIFIED_NOTE])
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

    _assert_body(parser, body, escalation, "# X\n\nMerged.")
    assert escalation.conflict_type == "principled"


def _assert_body(parser: Any, body: Any, escalation: Any, expected: str) -> None:
    """A reply that escalates never writes a page; its text goes in the block."""
    assert body is None
    assert escalation.conflicting_claims.endswith(expected)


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

    _assert_body(parser, body, escalation, "# X\n\nMerged.")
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
    pending = tmp_path / "wiki" / "_pending_questions.md"
    pending.parent.mkdir()
    tier4_escalate([escalation], pending, store=queue_store(pending))

    assert ("The last sentence." in pending.read_text(encoding="utf-8")) is kept_whole


#: Each reply up to its quote lines, and the text ahead of the escalation that
#: the queue block has to keep ("" where there is none to keep).
_REPLIES_WITH_A_LEAD = {
    "bold": ("**ESCALATE:** Disputed.", ""),
    "bold-word": ("**ESCALATE**: Disputed.", ""),
    "after-a-sentence": (
        "These two cannot both stand.\nESCALATE: Disputed.",
        "These two cannot both stand.",
    ),
    "after-ops": (
        '{"ops": [{"op": "append_section", "text": "Never cut."}]}\nESCALATE: Disputed.',
        '{"ops": [{"op": "append_section", "text": "Never cut."}]}',
    ),
    "after-no-new-claim": ("ADDS_NEW_CLAIM: false\nESCALATE: Disputed.", ""),
    "after-no-merge": ("NO_MERGE: nothing to add\nESCALATE: Disputed.", "NO_MERGE: nothing to add"),
}


@pytest.mark.parametrize("case", list(_REPLIES_WITH_A_LEAD))
def test_an_escalation_anywhere_in_the_reply_is_queued_and_nothing_written(
    parse: Any, case: str
) -> None:
    lead, kept = _REPLIES_WITH_A_LEAD[case]

    body, escalation = parse(f"{lead}\n{_PAGE_QUOTE}\n{_NEW_QUOTE}", TokenUsage())

    assert body is None
    assert escalation.conflict_type == "principled"
    label = "Model text returned by the merge, NOT applied to the page:\n"
    assert escalation.conflicting_claims == (label + kept if kept else "")


def test_an_escalate_line_the_page_already_has_is_page_text() -> None:
    page = "# X\n\nESCALATE: page the on-call person.\n"

    body, escalation = parse_tier3_merge(page + "\nMore.", _action(), "s/x.md", page)

    assert escalation is None
    assert body.startswith("# X")


@pytest.mark.parametrize(
    "labels",
    [
        ("**PAGE_QUOTE:**", "**NEW_QUOTE:**"),
        ("- PAGE_QUOTE:", "- NEW_QUOTE:"),
        ("**PAGE_QUOTE**:", "**NEW_QUOTE**:"),
    ],
    ids=["bold", "bulleted", "bold-word"],
)
def test_dressed_up_labels_are_read(parse: Any, labels: tuple[str, str]) -> None:
    text = (
        f"ESCALATE: Disputed.\n{labels[0]} Release branches are cut weekly.\n"
        f"{labels[1]} Release branches are never cut."
    )

    _, escalation = parse(text, TokenUsage())

    assert escalation.conflict_type == "principled"


def test_curly_quotes_and_dashes_compare_as_plain_ones() -> None:
    page = "- The team's on-call rota - weekly - is fixed."
    text = (
        "ESCALATE: Disputed.\n"
        "PAGE_QUOTE: \u201cThe team\u2019s on\u2013call rota \u2014 weekly \u2014 is fixed.\u201d\n"
        f"{_NEW_QUOTE}"
    )

    escalation = parse_tier3_merge_append(text, _action(), "s/x.md", page)[1]

    assert escalation.conflict_type == "principled"


def test_a_pair_that_reads_the_same_both_ways_round_is_not_believed() -> None:
    page = "- Releases are cut weekly.\n- Releases are never cut."
    observation = "Releases are never cut. Releases are cut weekly."
    text = (
        "ESCALATE: Disputed.\nPAGE_QUOTE: Releases are cut weekly.\n"
        "NEW_QUOTE: Releases are never cut."
    )

    escalation = parse_tier3_merge_append(text, _action(observation), "s/x.md", page)[1]

    assert escalation.conflict_type == "principled_unverified"


def test_an_unbelieved_quote_stays_in_the_description(parse: Any) -> None:
    text = "ESCALATE: Disputed.\nPAGE_QUOTE: Releases are daily."

    _, escalation = parse(text, TokenUsage())

    assert 'Page says: "Releases are daily."' in escalation.description


def test_a_label_further_down_the_returned_text_stays_in_it() -> None:
    merged = "# X\n\nThe form has a field.\nNEW_QUOTE: what the field is called."
    text = f"ESCALATE: Disputed.\n{_PAGE_QUOTE}\n{_NEW_QUOTE}\n---\n{merged}"

    body, escalation = _full(text, TokenUsage())

    assert body is None
    assert escalation.conflicting_claims.endswith(merged)
    assert escalation.conflict_type == "principled"


@pytest.mark.parametrize("conflict_type", ["principled", "principled_unverified"])
def test_a_cut_observation_is_replaced_by_the_whole_raw_text(
    tmp_path: Path, conflict_type: str
) -> None:
    raw = "A long note. " * 400 + "The last sentence."
    store = MagicMock()
    store.directory.return_value = tmp_path
    escalation = EscalationItem(
        raw_ref="s/x.md", entity_name="X", conflict_type=conflict_type, description="d"
    )

    attach_contradiction_writeback_copy(
        escalation,
        existing_path=tmp_path / "x.md",
        store=store,
        observations=raw[:2000],
        existing_body="body",
        source_text=raw,
    )

    assert "The last sentence." in escalation.conflicting_claims


def test_the_rule_does_not_tell_the_model_to_drop_a_conflict() -> None:
    assert "still return `ESCALATE:` with the quote you have" in MERGE_SYSTEM
    assert "do not return `ESCALATE:`" not in MERGE_SYSTEM


_DRESSED = [
    "## ESCALATE: Disputed.",
    "- ESCALATE: Disputed.",
    "`ESCALATE: Disputed.`",
    "*ESCALATE:* Disputed.",
    "> ESCALATE: Disputed.",
    "Escalate: Disputed.",
    "ESCALATE : Disputed.",
    "ESCALATE Disputed.",
    "ESCALATE",
    "ADDS_NEW_CLAIM: true ESCALATE: Disputed.",
]


@pytest.mark.parametrize("line", _DRESSED)
def test_a_dressed_up_escalation_is_queued_and_nothing_written(parse: Any, line: str) -> None:
    body, escalation = parse(f"{line}\n{_PAGE_QUOTE}\n{_NEW_QUOTE}", TokenUsage())

    assert body is None
    assert escalation is not None
    assert escalation.conflict_type == "principled"


@pytest.mark.parametrize(
    "line",
    [
        "We escalate outages to the person on call.",
        "- Escalation path: the on-call person.",
        "The ESCALATE: keyword is described in the handbook.",
        "Escalate outages at once.",
        "ESCALATE_AFTER is set to an hour.",
    ],
)
def test_prose_that_uses_the_word_is_appended(line: str) -> None:
    body, escalation = parse_tier3_merge_append(line, _action(), "s/x.md", _PAGE)

    assert escalation is None
    assert line in body


@pytest.mark.parametrize(
    "page_quote, new_quote",
    [
        ("Releases are cut weekly.", "Releases are cut weekly"),
        ("Releases are cut weekly", "Releases are cut weekly!"),
    ],
)
def test_quotes_that_differ_only_in_end_punctuation_are_not_two_sides(
    page_quote: str, new_quote: str
) -> None:
    page = "- Releases are cut weekly.\n- Releases are cut weekly"
    observation = "Releases are cut weekly\nReleases are cut weekly!"
    text = f"ESCALATE: Disputed.\nPAGE_QUOTE: {page_quote}\nNEW_QUOTE: {new_quote}"

    escalation = parse_tier3_merge_append(text, _action(observation), "s/x.md", page)[1]

    assert escalation.conflict_type == "principled_unverified"


def test_the_queued_raw_text_is_capped_and_the_raw_file_named(tmp_path: Path) -> None:
    raw = "A long note. " * 3000 + "The last sentence."
    store = MagicMock()
    store.directory.return_value = tmp_path
    escalation = EscalationItem(
        raw_ref="s/x.md", entity_name="X", conflict_type="principled", description="d"
    )

    attach_contradiction_writeback_copy(
        escalation,
        existing_path=tmp_path / "x.md",
        store=store,
        observations=raw[:2000],
        existing_body="body",
        source_text=raw,
    )

    assert "The last sentence." not in escalation.conflicting_claims
    assert (
        f"[Cut at 20000 of {len(raw)} characters; the raw file is s/x.md.]"
        in escalation.conflicting_claims
    )
    assert len(escalation.conflicting_claims) < 21_000


def test_the_quotes_stay_in_the_queued_description(tmp_path: Path) -> None:
    text = f"ESCALATE: Disputed.\n\nMore on why.\n{_PAGE_QUOTE}\n{_NEW_QUOTE}\n\nOne last word."
    escalation = parse_tier3_merge_append(text, _action(), "s/x.md", _PAGE)[1]
    pending = tmp_path / "wiki" / "_pending_questions.md"
    pending.parent.mkdir()

    tier4_escalate([escalation], pending, store=queue_store(pending))

    (block,) = parse_pending_questions(pending)
    assert block.answer_lines == []
    assert 'Page says: "Release branches are cut weekly."' in block.description
    assert 'Observation says: "Release branches are never cut."' in block.description
    assert "One last word." in block.description


def test_the_same_two_lines_quoted_for_both_sides_are_not_two_sides() -> None:
    """Lines that are apart on each side, so only the two quotes' equality can
    reject them: neither side holds the joined text."""
    page = "- Releases are cut weekly.\n- Commits are signed.\n- Releases are never cut."
    observation = "Releases are cut weekly.\nTags are kept.\nReleases are never cut."
    lines = "Releases are cut weekly.\nReleases are never cut."
    text = f"ESCALATE: Disputed.\nPAGE_QUOTE: {lines}\nNEW_QUOTE: {lines}"

    escalation = parse_tier3_merge_append(text, _action(observation), "s/x.md", page)[1]

    assert escalation.conflict_type == "principled_unverified"


_RUNBOOK = [
    "- Escalate: page the lead after ten minutes.",
    "## ESCALATE",
    "## Escalate: who to call",
    "ESCALATE: the database is read-only.",
]


@pytest.mark.parametrize("line", _RUNBOOK)
def test_a_runbook_line_from_the_note_is_written(line: str) -> None:
    observation = f"The runbook says:\n{line}\nKeep it short."

    body, escalation = parse_tier3_merge_append(line, _action(observation), "s/x.md", _PAGE)

    assert escalation is None
    assert line in body


@pytest.mark.parametrize("line", _RUNBOOK)
def test_a_runbook_line_from_the_note_is_merged_on_a_full_page(line: str) -> None:
    body, escalation = parse_tier3_merge(
        f"{_PAGE}\n{line}", _action(line), "s/x.md", _PAGE
    )

    assert escalation is None
    assert line in body


@pytest.mark.parametrize(
    "line",
    ["## ESCALATE: the two release rules disagree.", "- Escalate: these cannot both stand."],
)
def test_a_real_escalation_is_still_raised(parse: Any, line: str) -> None:
    observation = f"{_OBSERVATION}\n- Escalate: page the lead after ten minutes."

    body, escalation = parse(f"{line}\n{_PAGE_QUOTE}\n{_NEW_QUOTE}", TokenUsage())

    assert body is None
    assert escalation.conflict_type == "principled"
    _, also = parse_tier3_merge_append(
        f"{line}\n{_PAGE_QUOTE}\n{_NEW_QUOTE}", _action(observation), "s/x.md", _PAGE
    )
    assert also.conflict_type == "principled"


@pytest.mark.parametrize("batch_mode", [False, True], ids=["sync", "batch"])
def test_the_queue_block_holds_the_whole_raw_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch_mode: bool
) -> None:
    note = "Acme Corp conflicting update.\n" + "More of the same note. " * 200 + "The last line.\n"

    def responder(params: dict[str, Any]) -> str:
        if "## Existing page content" in params["messages"][0]["content"]:
            return "ESCALATE: Acme facts disagree."
        return _scripted_responder(params)

    root = _seed_root(tmp_path, "root", [note], with_acme=True)
    _clean_env(monkeypatch)
    client = _FakeClient(responder, allow_sync=not batch_mode)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
    _patch_uids(monkeypatch)
    store = _store_over(root)

    assert run(raw_store=store, wiki_store=store, store=store, batch_mode=batch_mode) == 0

    pending = (root / "wiki" / "_pending_questions.md").read_text(encoding="utf-8")
    assert "The last line." in pending


_HIDING = [
    "ESCALATE:",
    "ESCALATE",
    "ESCALATE: Disputed.",
    "- Escalate: the release rules disagree.",
]


@pytest.mark.parametrize("line", _HIDING)
@pytest.mark.parametrize("held_by", ["note", "page"])
def test_a_line_already_there_cannot_hide_a_quoted_escalation(
    parse: Any, line: str, held_by: str
) -> None:
    observation = f"{_OBSERVATION}\n{line}" if held_by == "note" else _OBSERVATION
    page = f"{_PAGE}\n{line}" if held_by == "page" else _PAGE
    action = _action(observation)
    reply = f"{line}\n{_PAGE_QUOTE}\n{_NEW_QUOTE}"
    parser = {
        _patch: lambda: parse_merge_ops_response(reply, action, "s/x.md", page)[:2],
        _full: lambda: parse_tier3_merge(reply, action, "s/x.md", page),
        _append: lambda: parse_tier3_merge_append(reply, action, "s/x.md", page),
    }[parse]

    body, escalation = parser()

    assert body is None
    assert escalation is not None
    assert escalation.conflict_type == "principled"


@pytest.mark.parametrize("line", ["ESCALATE:", "ESCALATE", *_RUNBOOK])
def test_a_note_with_quote_lines_of_its_own_is_written_not_questioned(line: str) -> None:
    note = f"{line}\nPAGE_QUOTE: what the page says\nNEW_QUOTE: what the note says"

    body, escalation = parse_tier3_merge_append(note, _action(note), "s/x.md", _PAGE)
    full_body, full_escalation = parse_tier3_merge(
        f"{_PAGE}\n{note}", _action(note), "s/x.md", _PAGE
    )

    assert escalation is None and full_escalation is None
    assert note in body and note in full_body


_MODEL_REASON = "These two cannot both stand."
_NOTE_PAGE_LINE = "PAGE_QUOTE: Release branches are cut weekly."
_NOTE_NEW_LINE = "NEW_QUOTE: Release branches are never cut."
#: A note that holds each line of the reply, never as one run.
_SCATTERED = (
    f"{_OBSERVATION}\nESCALATE: Disputed.\nfiller\n{_NOTE_PAGE_LINE}\nmore filler\n"
    f"{_NOTE_NEW_LINE}"
)
_BEATING = {
    "both-quotes-scattered": (f"ESCALATE: Disputed.\n{_PAGE_QUOTE}\n{_NEW_QUOTE}", _SCATTERED),
    "with-the-models-reason": (
        f"ESCALATE: Disputed.\n{_MODEL_REASON}\n{_PAGE_QUOTE}\n{_NEW_QUOTE}",
        _SCATTERED,
    ),
    "the-other-way-round": (f"ESCALATE: Disputed.\n{_NEW_QUOTE}\n{_PAGE_QUOTE}", _SCATTERED),
    "only-the-notes-sentence": (
        f"ESCALATE: Disputed.\n{_NEW_QUOTE}",
        f"ESCALATE: Disputed.\nfiller\n{_OBSERVATION}\n{_NOTE_NEW_LINE}",
    ),
    "no-escalate-line": (f"{_PAGE_QUOTE}\n{_NEW_QUOTE}", _SCATTERED),
}


@pytest.mark.parametrize("case", list(_BEATING))
def test_quotes_the_note_holds_apart_still_raise_a_question(parse: Any, case: str) -> None:
    reply, note = _BEATING[case]
    action = _action(note)
    parser = {
        _patch: lambda: parse_merge_ops_response(reply, action, "s/x.md", _PAGE)[:2],
        _full: lambda: parse_tier3_merge(reply, action, "s/x.md", _PAGE),
        _append: lambda: parse_tier3_merge_append(reply, action, "s/x.md", _PAGE),
    }[parse]

    body, escalation = parser()

    assert body is None
    assert escalation is not None


def _ops(text: str) -> str:
    return json.dumps({"ops": [{"op": "append_section", "text": text}], "adds_new_claim": True})


def test_quote_lines_inside_an_edit_refuse_it_and_raise_the_question() -> None:
    text = f"More.\nESCALATE: Disputed.\n{_PAGE_QUOTE}\n{_NEW_QUOTE}"

    body, escalation, fallback = parse_merge_ops_response(
        _ops(text), _action(), "s/x.md", _PAGE
    )

    assert body is None and not fallback
    assert escalation.conflict_type == "principled"
    assert "More." in escalation.conflicting_claims


def test_an_edit_that_writes_the_notes_own_run_of_quote_lines_is_applied() -> None:
    run_of_lines = f"{_NOTE_PAGE_LINE}\n{_NOTE_NEW_LINE}"

    body, escalation, _ = parse_merge_ops_response(
        _ops(run_of_lines), _action(run_of_lines), "s/x.md", _PAGE
    )

    assert escalation is None
    assert run_of_lines in body


@pytest.mark.parametrize("adds_new_claim", [True, False])
def test_a_malformed_edit_list_with_quote_lines_raises_the_question(adds_new_claim: bool) -> None:
    text = f"ESCALATE: Disputed.\n{_PAGE_QUOTE}\n{_NEW_QUOTE}"
    reply = json.dumps(
        {
            "ops": ["not an edit", {"op": "append_section", "text": text}],
            "adds_new_claim": adds_new_claim,
        }
    )

    body, escalation, fallback = parse_merge_ops_response(reply, _action(), "s/x.md", _PAGE)

    assert body is None and not fallback
    assert escalation.conflict_type == "principled"
    assert _NEW_QUOTE in escalation.conflicting_claims
