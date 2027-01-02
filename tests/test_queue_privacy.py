# SPDX-License-Identifier: Apache-2.0
"""Private values stay out of the files of the review queue.

Questions, their archive, the drop log and refused pages get a pointer where a rule flags a
value nobody cleared. Every person, organisation and address here is invented.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import doctor, storage
from athenaeum.answers import parse_pending_questions, raise_pending_question
from athenaeum.cli import main
from athenaeum.decisions import list_pending_decisions
from athenaeum.drops import safe_excerpt
from athenaeum.models import EscalationItem, render_frontmatter
from athenaeum.pii_attribution import build_attribution_context, value_key_for
from athenaeum.privacy_rules import active_rules
from athenaeum.queue_privacy import QueuePrivacy, cut_text, remote_view, revealed
from athenaeum.queue_scrub import scrub_queue
from athenaeum.storage import load_config, rule_revision
from athenaeum.storage.clears import BY_OPERATOR, Clear, append_clears
from athenaeum.storage.markers import pointer_text
from athenaeum.storage.screen import REVEALED_MARK, ScreeningError
from athenaeum.tiers import tier4_escalate
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    UNMAPPED,
    Model,
    compile_store,
    files_holding,
    note,
    opened,
    seed,
    text_of,
    without_ids,
)

TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])
QUEUE = "_pending_questions.md"
STREET = "123 Maple Street, Springfield, IL 62704"
CONFLICT_EMAIL = "ada.new@home.example.com"
SHORT_EMAIL = "desk@fooco.example.com"
VALUES = (CONFLICT_EMAIL, SHORT_EMAIL, STREET)
SHORT_TEXT = f"fooco moved. Write to {SHORT_EMAIL} or to {STREET}."
#: An untyped note stays out of git here, so its text must not get there another way.
HELD: dict[str, Any] = {
    "storage": {k: v for k, v in MAPPED["storage"].items() if k != "history"},
}


class QueueModel(Model):
    """Classifies one note as a page that clashes and one as a name too short to create."""

    def respond(self, params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        if "## Existing page content" in user:
            quote = re.search(r"Ada Quill can be reached at [^\n]*", user)
            assert quote is not None
            return (
                "ESCALATE: The page and the note differ.\nPAGE_QUOTE: Original body line.\n"
                f"NEW_QUOTE: {quote.group(0)}"
            )
        if "Extract entities from the raw observation" in user or "## Person hints" in user:
            if "fooco" in user:
                return json.dumps(
                    [
                        {
                            "name": "fooco",
                            "entity_type": "company",
                            "tags": [],
                            "access": "internal",
                            "observations": SHORT_TEXT,
                        }
                    ]
                )
            line = re.search(r"Ada Quill can be reached at [^\n]*", user)
            assert line is not None
            return json.dumps([{"candidate_uid": PERSON_UID, "observations": line.group(0)}])
        return super().respond(params)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout


def _with_history(root: Path) -> Path:
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    return root


def _two_questions(root: Path) -> None:
    note(root, 0, f"Ada Quill can be reached at {CONFLICT_EMAIL}, {STREET}\n")
    note(root, 1, f"{SHORT_TEXT}\n")


def _questions(root: Path) -> list[Any]:
    return parse_pending_questions(root / "wiki" / QUEUE)


def _item(description: str, **fields: Any) -> EscalationItem:
    return EscalationItem(
        **{
            "raw_ref": "sessions/a.md",
            "entity_name": "Ada Quill",
            "conflict_type": "principled",
            "description": description,
            **fields,
        }
    )


def _escalate(root: Path, *items: EscalationItem) -> int:
    with opened(root) as store:
        return tier4_escalate(
            list(items), root / "wiki" / QUEUE, config=load_config(root), store=store
        )


def _pair(value: str) -> str:
    return f'Passage 1: "Ada is at the old desk."\nPassage 2: "Ada is at {value}."'


def _old_block(root: Path, item: EscalationItem, monkeypatch: pytest.MonkeyPatch) -> str:
    """Queue *item* as a version without the step did; the id of its question."""
    with monkeypatch.context() as patched:
        patched.setattr(QueuePrivacy, "item", lambda self, item, **kw: item)
        _escalate(root, item)
    return str(_questions(root)[-1].id)


# -- a run ---------------------------------------------------------------------------------


@TRANSPORTS
@pytest.mark.parametrize("config", [{}, HELD], ids=["default", "held"])
def test_a_run_queues_and_commits_no_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, config: dict[str, Any]
) -> None:
    root = _with_history(seed(tmp_path / "k", config))
    _two_questions(root)
    assert compile_store(root, QueueModel({}), monkeypatch, batch=batch) == 0

    kinds = {pq.conflict_type for pq in _questions(root)}
    assert "short_name_escalated" in kinds and len(kinds) == 2
    assert f"wiki/{QUEUE}" in _git(root, "log", "--all", "--format=", "--name-only")
    log = _git(root, "log", "--all", "-p", "--", "wiki")
    for value in VALUES:
        held = files_holding(root, value)
        assert not {p for p in held if p.startswith("wiki/")}, value
        assert value not in log
        assert any(p.startswith(("vault/", "excluded/")) for p in held)
    if config is HELD:
        # The owner keeps this vault in the same repository; nothing else has a value.
        log = _git(root, "log", "--all", "-p", "--", ".", ":!vault")
        assert not any(value in log for value in VALUES)


class NameModel(Model):
    """Names a person the store has a page for, where the id of the page was asked for."""

    def respond(self, params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        if "Extract entities from the raw observation" in user or "## Person hints" in user:
            entity = {"name": "Ada Quill", "entity_type": "person", "tags": []}
            return json.dumps([{**entity, "access": "internal", "observations": SHORT_TEXT}])
        return super().respond(params)


@TRANSPORTS
def test_a_note_about_a_person_with_a_page_leaves_no_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _with_history(seed(tmp_path / "k", HELD))
    note(root, 0, f"Ada Quill: {SHORT_TEXT}\n")
    assert compile_store(root, NameModel({}), monkeypatch, batch=batch) == 0
    (question,) = _questions(root)
    assert "person's id" in question.description
    assert "fooco moved" in text_of(root, QUEUE)
    if not batch:
        assert "fooco moved" in text_of(root, "_drops.jsonl")
    log = _git(root, "log", "--all", "-p", "--", ".", ":!vault")
    for value in VALUES:
        assert value not in log
        assert not {p for p in files_holding(root, value) if p.startswith("wiki/")}


@TRANSPORTS
def test_an_answer_puts_the_pointer_on_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _with_history(seed(tmp_path / "k", HELD))
    _two_questions(root)
    assert compile_store(root, QueueModel({}), monkeypatch, batch=batch) == 0
    (short,) = [q for q in _questions(root) if q.conflict_type == "short_name_escalated"]
    _answer(root, short.id, COMPANY_UID)
    pages = {p.name: p.read_text() for p in (root / "wiki").glob("*.md")}
    page = next(text for name, text in pages.items() if name.startswith(COMPANY_UID))
    assert "fooco moved. Write to [sensitive:contact-details:" in page
    assert not any(v in text for v in VALUES for text in pages.values())


def _answer(root: Path, decision_id: str, verdict: str) -> None:
    with opened(root) as store:
        from athenaeum.answer_ingest import ingest_answers
        from athenaeum.decision_answers import apply_decision_answers, write_decision_answer

        write_decision_answer(
            store,
            decision_id=decision_id,
            decision_type="question",
            verdict=verdict,
            answerer={"kind": "human", "id": "operator"},
        )
        report = apply_decision_answers(store)
        assert [o.message for o in report.outcomes if not o.applied] == []
        ingest_answers(root / "wiki" / QUEUE, store, client=None, config=load_config(root))


def test_an_old_question_puts_no_value_on_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    old = _item(
        "Create suppressed.",
        entity_name="fooco",
        conflict_type="short_name_escalated",
        observation=SHORT_TEXT,
    ) if "observation" in EscalationItem.__dataclass_fields__ else _item(
        f"Create suppressed.\n\nObservation: {SHORT_TEXT}",
        entity_name="fooco",
        conflict_type="short_name_escalated",
    )  # fmt: skip
    qid = _old_block(root, old, monkeypatch)
    assert SHORT_EMAIL in text_of(root, QUEUE)
    _answer(root, qid, COMPANY_UID)
    pages = [p for p in files_holding(root, SHORT_EMAIL) if p.startswith("wiki/aaaa")]
    assert pages == []
    assert "[sensitive:contact-details:" in "".join(
        p.read_text() for p in (root / "wiki").glob(f"{COMPANY_UID}*")
    )


# -- the text ------------------------------------------------------------------------------


def test_nothing_private_is_the_same_block_and_makes_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _item(_pair("the new desk"), conflicting_claims="New claim:\nthe new desk")
    now, before = seed(tmp_path / "a", UNMAPPED), seed(tmp_path / "b", UNMAPPED)
    _escalate(now, item)
    _old_block(before, item, monkeypatch)
    assert text_of(now, QUEUE) == text_of(before, QUEUE)
    assert not list(now.rglob("*attribution*"))


def test_a_cleared_value_stays_in_a_question_about_its_page(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        config = load_config(root)
        context = build_attribution_context(store, config)
        key = value_key_for(context, CONFLICT_EMAIL)
        (rule,) = [r for r in active_rules(config) if r.name == "contact-details"]
        said = Clear(PERSON_UID, rule.name, rule_revision(rule), key, BY_OPERATOR)
        append_clears(store, [said])
        step = QueuePrivacy(store, config)
        about = step.item(_item(f"She is at {CONFLICT_EMAIL}.", compiled_page=PERSON_PAGE))
        other = step.item(_item(f"She is at {CONFLICT_EMAIL}."))
    assert CONFLICT_EMAIL in about.description
    assert CONFLICT_EMAIL not in other.description


def test_an_allowlisted_value_stays_without_a_page(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    (root / "wiki" / "_pii-allowlist.yml").write_text(
        f'- value: "{SHORT_EMAIL}"\n  reason: "a public desk"\n', encoding="utf-8"
    )
    _escalate(root, _item(_pair(SHORT_EMAIL)))
    assert SHORT_EMAIL in text_of(root, QUEUE)


def test_a_description_has_no_part_of_a_withheld_value() -> None:
    from athenaeum.page_description import DESCRIPTION_MAX_CHARS, normalize_description

    for pad in range(DESCRIPTION_MAX_CHARS - len(STREET) - 4, DESCRIPTION_MAX_CHARS + 2):
        text = f"{'x' * pad} {STREET} and more words after it"
        assert "123" not in (normalize_description(text) or "").replace("123 Maple Street", "")


def test_a_cut_never_leaves_half_a_value() -> None:
    text = f"Write to {SHORT_EMAIL} soon."
    for limit in range(len(text)):
        cut = cut_text(text, limit)
        assert text.startswith(cut) and len(cut) <= limit
        assert SHORT_EMAIL in cut or cut in text[: text.index(SHORT_EMAIL)]
    pointer = pointer_text("contact-details", "ab" * 16)
    assert safe_excerpt(f"{'x' * 480} {pointer}").strip("x ") == ""


def test_a_refused_private_place_stops_the_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage import cards

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError("no")

    root = seed(tmp_path / "k", MAPPED)
    with monkeypatch.context() as patched:
        patched.setattr(cards.Cards, "put", refuse)
        with pytest.raises(PermissionError):
            _escalate(root, _item(_pair(SHORT_EMAIL)))
    assert not (root / "wiki" / QUEUE).exists()


# -- the same question ---------------------------------------------------------------------


def test_the_settled_pairs_lose_a_text_with_a_value(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    pairs = root / "raw" / "_resolved_contradictions.jsonl"
    rows = [
        {"fingerprint": "f", "member_key": "m", "pair_text": f"a at {STREET.casefold()}"},
        {"fingerprint": "g", "member_key": "n", "pair_text": "nothing here"},
    ]
    pairs.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    with opened(root) as store:
        found = scrub_queue(store, None, apply=True)
    assert found.values == {"raw/_resolved_contradictions.jsonl": 1}
    first, second = (json.loads(line) for line in pairs.read_text().splitlines())
    assert (first["fingerprint"], first["member_key"], first["pair_text"]) == ("f", "m", None)
    assert second == rows[1]


@pytest.mark.parametrize("scrubbed", [False, True], ids=["old", "scrubbed"])
def test_an_open_question_is_not_raised_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scrubbed: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    item = _item(_pair(SHORT_EMAIL))
    qid = _old_block(root, item, monkeypatch)
    if scrubbed:
        with opened(root) as store:
            scrub_queue(store, None, apply=True)
        assert SHORT_EMAIL not in text_of(root, QUEUE)
    _escalate(root, item)
    assert [q.id for q in _questions(root)] == [qid]


def test_the_same_new_text_is_one_question_and_other_values_are_others(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    _escalate(root, _item(_pair(SHORT_EMAIL)))
    _escalate(root, _item(_pair(SHORT_EMAIL)))
    assert len(_questions(root)) == 1
    _escalate(root, _item(_pair(CONFLICT_EMAIL)))
    assert len(_questions(root)) == 2


# -- listings ------------------------------------------------------------------------------


def test_the_owner_sees_the_value_and_a_missing_one_is_said(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    _escalate(root, _item(_pair(SHORT_EMAIL)))

    def listed(**kwargs: Any) -> dict[str, Any]:
        with opened(root) as store:
            (item,) = list_pending_decisions(store, **kwargs)
        return item

    plain = listed()
    assert SHORT_EMAIL not in json.dumps(plain) and plain["values_withheld"] == 1
    shown = listed(include_sensitive=True)
    assert SHORT_EMAIL in json.dumps(shown) and "values_withheld" not in shown
    assert not {p for p in files_holding(root, SHORT_EMAIL) if p.startswith("wiki/")}

    for card in (root / "vault").rglob("*.md"):
        card.unlink()
    gone = listed(include_sensitive=True)
    assert gone["values_withheld"] == 1 and "Ada is at the old desk" in json.dumps(gone)


def _call(server: Any, tool: str, **args: Any) -> str:
    async def go() -> Any:
        return await server.call_tool(tool, args)

    result = asyncio.run(go())
    return json.dumps(result.structured_content) + str(result.content)


QUEUE_TOOLS = (
    "list_pending_questions",
    "list_pending_decisions",
    "list_pending_merges",
    "queue_digest",
)


def _server(root: Path, cache: Path, **kwargs: Any) -> Any:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server

    config = load_config(root)
    return create_server(
        storage.facade_for(root, config), cache_dir=cache, config=config, **kwargs
    )


@pytest.mark.parametrize("sensitive_reads", [False, True], ids=["off", "on"])
def test_an_old_row_is_masked_for_a_remote_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sensitive_reads: bool
) -> None:
    from athenaeum.remote_policy import build_remote_policy

    root = seed(tmp_path / "k", MAPPED)
    qid = _old_block(root, _item(_pair(SHORT_EMAIL), entity_name=CONFLICT_EMAIL), monkeypatch)
    before = text_of(root, QUEUE)
    policy = build_remote_policy(profile="remote", sensitive_reads=sensitive_reads)
    server = _server(root, tmp_path / "cache", transport="http", remote_policy=policy)
    replies = {name: _call(server, name) for name in QUEUE_TOOLS}
    for name, reply in replies.items():
        assert not any(value in reply for value in VALUES), name
    # No key was made yet, so there is no id that is safe to show.
    assert not any(qid in reply for reply in replies.values())
    assert "value withheld" in replies["list_pending_questions"]
    assert text_of(root, QUEUE) == before


def test_with_an_allowlist_that_cannot_be_read_every_value_is_masked(tmp_path: Path) -> None:
    from athenaeum.pii_attribution import value_context
    from athenaeum.privacy_decide import Standing, masked_text

    root = seed(tmp_path / "k", MAPPED)
    (root / "wiki" / "_pii-allowlist.yml").symlink_to(tmp_path / "nowhere")
    with opened(root) as store:
        config = storage.root_config(store)
        context = value_context(store, config)
        assert context is not None
        shown, found = masked_text(
            f"Ask {SHORT_EMAIL} now.", page="", standing=Standing(context), config=config
        )
    assert found == 1 and SHORT_EMAIL not in shown


def test_a_server_without_sensitive_reads_never_resolves_a_pointer(tmp_path: Path) -> None:
    from athenaeum.remote_policy import build_remote_policy

    root = seed(tmp_path / "k", MAPPED)
    _escalate(root, _item(_pair(SHORT_EMAIL)))
    local = _server(root, tmp_path / "cache")
    assert SHORT_EMAIL in _call(local, "list_pending_decisions", include_sensitive=True)
    policy = build_remote_policy(profile="remote", sensitive_reads=False)
    remote = _server(root, tmp_path / "cache", transport="http", remote_policy=policy)
    reply = _call(remote, "list_pending_decisions", include_sensitive=True)
    # Not even the pointer: it is the same wherever the value stands.
    assert SHORT_EMAIL not in reply and "[sensitive:contact-details:" not in reply
    assert "[sensitive:contact-details \\u2014 value withheld]" in reply
    assert "values_withheld" not in reply


def test_a_raised_decision_holds_no_value(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    server = _server(root, tmp_path / "cache")
    reply = _call(
        server, "raise_decision", question=f"Keep {SHORT_EMAIL}?", context=f"Found at {STREET}."
    )
    assert '"ok": true' in reply and SHORT_EMAIL not in reply
    assert not any(value in text_of(root, QUEUE) for value in VALUES)


def test_masking_reads_only(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        rows = [{"id": "898594795127", "text": f"at {SHORT_EMAIL}", "n": 1}]
        masked = remote_view(store, load_config(root))(rows)
    assert masked[0]["id"] is None and SHORT_EMAIL not in masked[0]["text"]
    assert not list(root.rglob("*attribution*"))


# -- old files -----------------------------------------------------------------------------


def _old_files(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    wiki = root / "wiki"
    qid = _old_block(
        root,
        _item(_pair(SHORT_EMAIL), entity_name=CONFLICT_EMAIL, conflicting_claims=f"At {STREET}"),
        monkeypatch,
    )
    (wiki / "_pending_questions_archive.md").write_text(
        text_of(root, QUEUE).replace("- [ ]", "- [x]"), encoding="utf-8"
    )
    (wiki / "_drops.jsonl").write_text(
        json.dumps({"drop_id": "d", "excerpt": f"lives at {STREET}"}) + "\n", encoding="utf-8"
    )
    parked = wiki / "_type_rejected"
    parked.mkdir()
    meta = {"uid": "aaaa0009", "type": "x", "emails": [SHORT_EMAIL]}
    (parked / "a.md").write_text(render_frontmatter(meta) + f"\nAt {STREET}.\n")
    (root / "raw" / "_resolved_contradictions.jsonl").write_text(
        json.dumps({"fingerprint": "f", "pair_text": f"a\n##\nat {SHORT_EMAIL}"}) + "\n"
    )
    with opened(root) as store:
        list_pending_decisions(store)  # makes the copies of the questions
    return qid


def _run_scrub(
    root: Path, capsys: pytest.CaptureFixture[str], *args: str
) -> tuple[dict[str, Any], str]:
    assert main(["decisions", "scrub-pii", "--path", str(root), "--json", *args]) == 0
    out = capsys.readouterr()
    return json.loads(out.out), out.out + out.err


def test_scrub_counts_first_and_then_withholds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    qid = _old_files(root, monkeypatch)
    before = {p: p.read_bytes() for p in (root / "wiki").rglob("*") if p.is_file()}

    dry, printed = _run_scrub(root, capsys)
    assert not dry["applied"] and set(dry["queue_files"]) >= {
        QUEUE, "_pending_questions_archive.md", "_drops.jsonl", "_type_rejected/",
        "raw/_resolved_contradictions.jsonl",
    }  # fmt: skip
    assert not any(value in printed for value in VALUES)
    assert {p: p.read_bytes() for p in before} == before
    assert not [p for p in (root / "vault").rglob("*") if p.is_file()]

    with opened(root) as store:
        warned = doctor.check_queue_values(load_config(root), store)
    assert warned.status == "warn" and "scrub-pii" in warned.fix
    assert str(dry["queue_values"]) in warned.detail

    _run_scrub(root, capsys, "--apply")
    for value in VALUES:
        assert {p.split("/")[0] for p in files_holding(root, value)} == {"vault"}, value
    (question,) = _questions(root)
    assert question.id == qid and not question.answered
    with opened(root) as store:
        assert doctor.check_queue_values(load_config(root), store).status == "ok"
        (item,) = list_pending_decisions(store, include_sensitive=True)
    assert item["id"] == qid and SHORT_EMAIL in json.dumps(item)
    after = text_of(root, QUEUE)
    _run_scrub(root, capsys, "--apply")
    assert text_of(root, QUEUE) == after


def test_scrub_leaves_a_waiting_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    _old_block(root, _item(_pair(SHORT_EMAIL)), monkeypatch)
    queue = root / "wiki" / QUEUE
    queue.write_text(
        queue.read_text().replace("- [ ]", "- [x]").rstrip() + f"\n\nUse {CONFLICT_EMAIL}.\n"
    )
    before = queue.read_bytes()
    with opened(root) as store:
        found = scrub_queue(store, None, apply=True)
    assert queue.read_bytes() == before
    assert (found.total, found.waiting > 0, found.in_answers) == (0, True, 1)


def test_a_caller_cannot_choose_an_id(tmp_path: Path) -> None:
    pending = tmp_path / QUEUE
    raise_pending_question(pending, "Really?", "First line.\n**Id**: 0123456789ab")
    (question,) = parse_pending_questions(pending)
    assert question.id != "0123456789ab"


def test_a_refused_page_is_parked_without_its_values(tmp_path: Path) -> None:
    from athenaeum.models import parse_frontmatter
    from athenaeum.wiki_write_guard import guard_entity_write_type

    root = seed(tmp_path / "k", MAPPED)
    meta = {"uid": "aaaa0009", "type": "nonsense", "emails": [SHORT_EMAIL], "description": STREET}
    text = render_frontmatter(meta) + f"\nAt {STREET}.\n"
    with opened(root) as store:
        assert not guard_entity_write_type(store, "a.md", text, meta, source="test")
    parked = text_of(root, "_type_rejected/a.md")
    assert not any(value in parked for value in VALUES)
    fields, body = parse_frontmatter(parked)
    assert fields["uid"] == "aaaa0009" and fields["emails"][0].startswith("[sensitive:")
    assert "At [sensitive:" in body


def _correction(value: Any) -> EscalationItem:
    from athenaeum.corrections import compute_correction_id, render_correction_id_marker

    target = {"uid": COMPANY_UID}
    marker = compute_correction_id(
        schema_version=1, target=target, op="set", field_name="contact_note", value=value
    )
    lines = [
        f"Target: {json.dumps(target)}",
        "Field: contact_note",
        "Op: set",
        f"Value: {value!r}",
        "Source: test",
        f"Reason: seen at {STREET}",
        render_correction_id_marker(marker),
    ]
    return _item("\n".join(lines), entity_name="Larkspur", conflict_type="field-correction")


@pytest.mark.parametrize("old", [False, True], ids=["new", "old"])
def test_a_field_correction_can_still_be_ratified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: bool
) -> None:
    """Its value is withheld like any other, and looked up when the answer is applied."""
    from athenaeum.corrections import EscalatedCorrection, parse_escalated_correction

    fields = {"contact_note": {"shape": "scalar", "writers": ["somebody"]}}
    root = seed(tmp_path / "k", {**MAPPED, "librarian": {"corrections": {"fields": fields}}})
    item = _correction(f"write to {SHORT_EMAIL}")
    if old:
        _old_block(root, item, monkeypatch)
        with opened(root) as store:
            found = scrub_queue(store, None, apply=True)
        assert (found.left, found.total) == (0, 2)
    else:
        _escalate(root, item)
    assert not any(value in text_of(root, QUEUE) for value in VALUES)
    (question,) = _questions(root)
    assert isinstance(parse_escalated_correction(question.description), str)
    with opened(root) as store:
        whole = revealed(question.description, store).replace(REVEALED_MARK, "")
    parsed = parse_escalated_correction(whole)
    assert isinstance(parsed, EscalatedCorrection)
    assert parsed.value == f"write to {SHORT_EMAIL}"

    queue = root / "wiki" / QUEUE
    queue.write_text(queue.read_text().replace("- [ ]", "- [x]").rstrip() + "\n\nratify\n")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    main(["ingest-answers", "--path", str(root)])
    assert _questions(root) == []
    assert f"contact_note: write to {SHORT_EMAIL}" in (root / "wiki" / COMPANY_PAGE).read_text()


def test_scrub_goes_on_past_a_question_it_cannot_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.queue_scrub import _Scrubber

    root = seed(tmp_path / "k", MAPPED)
    bad = _old_block(root, _item(_pair(SHORT_EMAIL)), monkeypatch)
    _old_block(root, _item(_pair(CONFLICT_EMAIL)), monkeypatch)
    same_id = _Scrubber._same_id
    monkeypatch.setattr(
        _Scrubber,
        "_same_id",
        staticmethod(lambda new, pq, index: None if pq.id == bad else same_id(new, pq, index)),
    )
    with opened(root) as store:
        found = scrub_queue(store, None, apply=True)
    assert found.left == 1 and bad in found.unreadable[0]
    text = text_of(root, QUEUE)
    assert SHORT_EMAIL in text and CONFLICT_EMAIL not in text


def test_doctor_reports_settings_it_cannot_use(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        bad = {**load_config(root), "privacy": {"rules": "nonsense"}}
        assert doctor.check_queue_values(bad, store).status in ("skip", "warn")


# -- a private place that cannot be written ------------------------------------------------


@TRANSPORTS
def test_a_note_waits_until_its_values_can_be_put_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    from athenaeum.storage import cards

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError("no")

    root = _with_history(seed(tmp_path / "k", HELD))
    _two_questions(root)
    with monkeypatch.context() as patched:
        patched.setattr(cards.Cards, "put", refuse)
        compile_store(root, QueueModel({}), monkeypatch, batch=batch)
    assert len(list((root / "raw" / "sessions").glob("*.md"))) == 2
    assert not {p for v in VALUES for p in files_holding(root, v) if p.startswith("wiki/")}

    # A note that failed waits a while.
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")
    assert compile_store(root, QueueModel({}), monkeypatch, batch=batch) == 0
    kinds = [pq.conflict_type for pq in _questions(root)]
    assert len(kinds) == len(set(kinds)) == 2
    assert not list((root / "raw" / "sessions").glob("*.md"))
    assert text_of(root, PERSON_PAGE).count("Original body line.") == 1


# -- a parked note -------------------------------------------------------------------------


def test_a_quarantined_note_stays_out_of_commits_as_it_did(tmp_path: Path) -> None:
    from athenaeum.storage.backends import git as git_backend

    root = _with_history(seed(tmp_path / "k", HELD))
    note(root, 0, f"At {STREET}.\n")
    with opened(root):
        git_backend.commit_repo(root, "held in raw")
        (source,) = (root / "raw" / "sessions").iterdir()
        parked = root / "wiki" / "_quarantine" / "sessions" / source.name
        parked.parent.mkdir(parents=True)
        source.rename(parked)
        git_backend.commit_repo(root, "moved")
    assert parked.is_file()
    assert "_quarantine" not in _git(root, "log", "--all", "--format=", "--name-only")


def test_a_note_a_page_rule_holds_stays_out_of_commits_when_it_is_parked(tmp_path: Path) -> None:
    from athenaeum.remember import write_raw_intake
    from athenaeum.storage.backends import git as git_backend

    rule = {"name": "own", "select": {"label": "personal"}, "to": {"store": "vault"}}
    config = copy.deepcopy(MAPPED) | {"privacy": {"rules": [rule]}}
    config["storage"]["history"] = "git"
    root = _with_history(seed(tmp_path / "k", config))
    with opened(root):
        text = "---\naccess: personal\n---\n\nA quiet harbour.\n"
        source = Path(write_raw_intake(root / "raw" / "sessions", text))
        parked = root / "wiki" / "_quarantine" / "sessions" / source.name
        parked.parent.mkdir(parents=True)
        source.rename(parked)
        git_backend.commit_repo(root, "moved")
    assert _git(root, "log", "--all", "--format=%h", "-S", "quiet harbour") == ""


def test_a_shown_value_pasted_into_an_answer_is_refused(tmp_path: Path) -> None:
    """As into a page (athenaeum#3999): the reason says to write the pointer instead."""
    root = seed(tmp_path / "k", MAPPED)
    _escalate(root, _item(_pair(SHORT_EMAIL)))
    (question,) = _questions(root)
    with pytest.raises(ScreeningError, match="pointers in place"):
        _answer(root, question.id, f"Use {REVEALED_MARK}{SHORT_EMAIL}.")
    assert len(_questions(root)) == 1


# -- text that looks like the engine's -----------------------------------------------------

LOOKALIKES = {
    "comment": "<!-- {} -->",
    "marker": "<!-- athenaeum:coordinate-batch-members {} -->",
    "members": "Members involved: {}",
    "id": "Correction ID: {}",
    "target": "Target: {}",
    "value": "Value: {}",
}
ALL_VALUES = f"{SHORT_EMAIL}, {STREET}"


@pytest.mark.parametrize("kind", ["principled", "field-correction", "short_name_escalated"])
@pytest.mark.parametrize("form", LOOKALIKES)
def test_a_line_that_looks_like_the_engines_is_no_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, form: str
) -> None:
    line = LOOKALIKES[form].format(ALL_VALUES)
    item = _item(f"Differs.\n{line}\n\n{line}", conflict_type=kind, conflicting_claims=line)
    new, old = seed(tmp_path / "new", MAPPED), seed(tmp_path / "old", MAPPED)
    _escalate(new, item)
    assert not any(value in text_of(new, QUEUE) for value in VALUES)
    _old_block(old, item, monkeypatch)
    with opened(old) as store:
        assert doctor.check_queue_values(load_config(old), store).status == "warn"
        scrub_queue(store, None, apply=True)
        assert doctor.check_queue_values(load_config(old), store).status == "ok"
    assert not any(value in text_of(old, QUEUE) for value in VALUES)


@TRANSPORTS
def test_a_lookalike_in_a_note_reaches_no_page_by_an_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    text = f"fooco moved.\n<!-- {SHORT_EMAIL} -->\nMembers involved: {STREET}"
    monkeypatch.setattr("tests.test_queue_privacy.SHORT_TEXT", text)
    root = _with_history(seed(tmp_path / "k", HELD))
    note(root, 1, f"{text}\n")
    assert compile_store(root, QueueModel({}), monkeypatch, batch=batch) == 0
    (question,) = _questions(root)
    _answer(root, question.id, COMPANY_UID)
    log = _git(root, "log", "--all", "-p", "--", ".", ":!vault")
    for value in VALUES:
        assert value not in log
        assert not {p for p in files_holding(root, value) if p.startswith("wiki/")}


def test_the_engines_own_lines_stay(tmp_path: Path) -> None:
    from athenaeum.verdict_effects import parse_coordinate_batch_members

    root = seed(tmp_path / "k", MAPPED)
    memory = root / "raw" / "auto-memory" / "scope"
    memory.mkdir(parents=True)
    (memory / "4155550137.md").write_text("x\n")
    members = [{"pair": "4155550137+4155550138", "dimensions": ["place"]}]
    marker = f"<!-- athenaeum:coordinate-batch-members {json.dumps(members)} -->"
    with opened(root) as store:
        step = QueuePrivacy(store, load_config(root))
        batch = step.item(_item(f"Do these differ?\n{marker}", decision_kind="coordinate"))
        pair = step.item(_item("Members involved: scope/4155550137.md, desk@fooco.example.com"))
    assert parse_coordinate_batch_members(batch.description) == members
    assert "scope/4155550137.md" in pair.description
    assert SHORT_EMAIL not in pair.description


# -- fields of a refused page --------------------------------------------------------------


@pytest.mark.parametrize("scrubbed", [False, True], ids=["new", "old"])
@pytest.mark.parametrize("field", ["source", "ref", "kind", "email_id", "updated_at", "path"])
def test_a_field_name_exempts_nothing(tmp_path: Path, field: str, scrubbed: bool) -> None:
    from athenaeum.models import parse_frontmatter
    from athenaeum.wiki_write_guard import guard_entity_write_type

    root = seed(tmp_path / "k", MAPPED)
    meta: dict[str, Any] = {
        "uid": "aaaa0009",
        "type": "nonsense",
        "name": f"Desk {SHORT_EMAIL}",
        field: ALL_VALUES,
        "id": "442079460958",
        "seen_at": "2026-12-30 4155550137",
        "called_at": "2026-12-30 415.555.0137",
        "sources": [{"session": "sessions/20240410T120000Z-aabbccd0.md", "excerpt": STREET}],
        "contacts": {CONFLICT_EMAIL: "home"},
        "phone": 14155550137,
        "created": "2026-12-30T04:24:09Z",
    }
    text = render_frontmatter(meta) + "\nBody.\n"
    with opened(root) as store:
        if scrubbed:
            (root / "wiki" / "_type_rejected").mkdir()
            (root / "wiki" / "_type_rejected" / "a.md").write_text(text)
            row = json.dumps({"filename": "a.md", "name": meta["name"]}) + "\n"
            (root / "wiki" / "_type_rejected.jsonl").write_text(row)
            scrub_queue(store, None, apply=True)
            assert doctor.check_queue_values(load_config(root), store).status == "ok"
        else:
            guard_entity_write_type(store, "a.md", text, meta, source="test")
    parked = text_of(root, "_type_rejected/a.md") + text_of(root, "_type_rejected.jsonl")
    assert not any(value in parked for value in (*VALUES, "4155550137", "415.555.0137", meta["id"]))
    fields, _ = parse_frontmatter(text_of(root, "_type_rejected/a.md"))
    assert fields["uid"] == "aaaa0009" and fields["created"] == meta["created"]
    assert fields["sources"][0]["session"] == meta["sources"][0]["session"]


# -- a caller who may see no value ---------------------------------------------------------


def test_a_remote_raise_says_nothing_about_a_value(tmp_path: Path) -> None:
    from athenaeum.remote_policy import build_remote_policy

    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        QueuePrivacy(store, load_config(root)).text(f"at {SHORT_EMAIL}")
    before = {p for p in (root / "vault").rglob("*") if p.is_file()}
    policy = build_remote_policy(profile="remote", sensitive_reads=True)
    server = _server(root, tmp_path / "cache", transport="http", remote_policy=policy)
    replies = []
    for value in (SHORT_EMAIL, "somebody.else@fooco.example.com"):
        reply = _call(server, "raise_decision", question="Is it so?", context=f"At {value}.")
        assert "[sensitive:contact-details \\u2014 value withheld]" in reply
        replies.append(reply)
        listed = _call(server, "list_pending_questions")
        assert "[sensitive:contact-details:" not in listed + reply
    blocks = [re.search(r"Description.*", reply) for reply in replies]
    assert blocks[0] and blocks[1]
    texts = [re.sub("rid-[a-p]{24}", "<id>", block.group()) for block in blocks]
    assert texts[0] == texts[1]
    assert {p for p in (root / "vault").rglob("*") if p.is_file()} == before


# -- a settled question --------------------------------------------------------------------


def test_a_settled_pair_hides_no_question_about_another_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import tiers
    from athenaeum.fingerprint import _pair_text_from_passages, normalize_side, record_resolution

    def alike(texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(tiers, "embed_texts", alike)
    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        settled = QueuePrivacy(store, load_config(root)).text(f"Ada is at {SHORT_EMAIL}.")
        record_resolution(
            store,
            fingerprint="f" * 16,
            verdict="human-answered",
            resolved_by="human",
            source_verdict_id="q",
            pair_text=_pair_text_from_passages(
                normalize_side("Ada is at the old desk."), normalize_side(settled)
            ),
        )
        raised: list[Any] = []
        find = tiers.find_resolved_record

        def finding(*args: Any, **kwargs: Any) -> Any:
            raised.append(find(*args, **kwargs))
            return raised[-1]

        monkeypatch.setattr(tiers, "find_resolved_record", finding)
    _escalate(root, _item(_pair(CONFLICT_EMAIL)))
    assert raised and not any(raised)
    assert len(_questions(root)) == 1
    raised.clear()
    _escalate(root, _item(f"Reworded.\n{_pair(SHORT_EMAIL)}".replace("the old", "an old")))
    assert any(raised)


# -- what the owner sees -------------------------------------------------------------------


def _shown(capsys: pytest.CaptureFixture[str], *args: str) -> str:
    assert main(list(args)) == 0
    return capsys.readouterr().out


def test_the_owner_sees_the_note_and_the_claims(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    _escalate(root, _item(f"Differs.\n\nAt {STREET}", conflicting_claims=f"At {SHORT_EMAIL}"))
    listing = ("decisions", "list", "--path", str(root))
    for form in ((), ("--json",)):
        plain = _shown(capsys, *listing, *form)
        assert "withheld" in plain and SHORT_EMAIL not in plain and STREET not in plain
        shown = _shown(capsys, *listing, *form, "--include-sensitive")
        assert SHORT_EMAIL in shown and STREET in shown and "withheld" not in shown
    (item,) = json.loads(_shown(capsys, *listing, "--json"))
    assert item["values_withheld"] == 2


def test_the_owner_sees_a_drop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from athenaeum.drops import record_drop

    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        record_drop(
            store, raw_ref="s/a.md", stage="other", reason=f"because {SHORT_EMAIL}",
            content=f"\nat {STREET}", run_id="r",
        )  # fmt: skip
    assert not any(value in text_of(root, "_drops.jsonl") for value in VALUES)
    (row,) = json.loads(_shown(capsys, "drops", "list", "--path", str(root), "--json"))
    assert row["values_withheld"] == 2
    shown = _shown(capsys, "drops", "list", "--path", str(root), "--include-sensitive")
    assert SHORT_EMAIL in shown and STREET in shown


# -- rows and other files ------------------------------------------------------------------


def test_a_row_is_read_before_it_is_searched(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    wiki = root / "wiki"
    (wiki / "_decisions_queue.jsonl").write_text(json.dumps({"id": "898594795127"}) + "\n")
    with opened(root) as store:
        assert doctor.check_queue_values(load_config(root), store).status == "ok"
        (wiki / "_drops.jsonl").write_text(json.dumps({"excerpt": "x\n+1 415 555 0137"}) + "\n")
        assert scrub_queue(store, None, apply=True).values == {"_drops.jsonl": 1}
    assert "0137" not in without_ids(text_of(root, "_drops.jsonl"))


def test_every_raiser_goes_through_the_step(tmp_path: Path) -> None:
    from athenaeum.subject_population import (
        PageDecision,
        SubjectPopulationReport,
        SubjectRegistry,
        apply_subject_population,
    )

    source = Path(doctor.__file__).parent
    direct = {
        path.name
        for path in source.rglob("*.py")
        if re.search(r"(?<!def )\braise_pending_question\(\s*\w", path.read_text("utf-8"))
    }
    # A question about a withheld value is the engine's own text and never holds the value.
    assert direct == {"queue_privacy.py", "privacy_questions.py"}

    root = seed(tmp_path / "k", MAPPED)
    page = root / "wiki" / PERSON_PAGE
    decision = PageDecision(
        uid=PERSON_UID, name=SHORT_EMAIL, type="person", path=page,
        subject="undeterminable", reason="undeterminable-ambiguous",
    )  # fmt: skip
    with opened(root) as store:
        apply_subject_population(
            SubjectPopulationReport(scanned=1, decisions=[decision]), SubjectRegistry(), store=store
        )
    assert "[sensitive:contact-details:" in text_of(root, QUEUE)
    assert SHORT_EMAIL not in text_of(root, QUEUE)


def test_a_typed_id_line_changes_no_id(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", UNMAPPED)
    _escalate(root, _item("Is it so?"))
    (before,) = _questions(root)
    queue = root / "wiki" / QUEUE
    answered = queue.read_text().replace("- [ ]", "- [x]").rstrip()
    queue.write_text(f"{answered}\n\nYes:\n**Id**: 0123456789ab\n")
    (after,) = _questions(root)
    assert after.id == before.id
    assert "**Id**: 0123456789ab" in after.answer_lines


def test_a_scrub_reads_the_recorded_decisions_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The work for one question does not grow with the number of questions."""
    from athenaeum import privacy_decide
    from athenaeum.storage import cards

    root = seed(tmp_path / "k", MAPPED)
    with monkeypatch.context() as patched:
        patched.setattr(QueuePrivacy, "item", lambda self, item, **kw: item)
        _escalate(root, *(_item(_pair(f"desk{i}@fooco.example.com")) for i in range(30)))
    calls = {"read_clears": 0, "_stored_index": 0, "_write_index": 0}

    def counted(owner: Any, name: str) -> None:
        real = getattr(owner, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            calls[name] += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, call)

    counted(privacy_decide, "read_clears")
    counted(cards.Cards, "_stored_index")
    counted(cards.Cards, "_write_index")
    lines: list[str] = []
    monkeypatch.setattr("athenaeum.queue_scrub._REPORT_EVERY", 10)
    with opened(root) as store:
        assert scrub_queue(store, None, apply=True, progress=lines.append).total == 30
    assert max(calls.values()) <= 2, calls
    assert lines == [f"wiki/{QUEUE}: {n} of 30 questions" for n in (10, 20, 30)]


@pytest.mark.parametrize("at", ["card", "file"])
def test_a_stopped_scrub_can_be_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    from athenaeum.storage import cards

    class Stopped(BaseException):
        pass

    def stop(*args: Any, **kwargs: Any) -> Any:
        raise Stopped

    root = seed(tmp_path / "k", MAPPED)
    ids = [_old_block(root, _item(_pair(v)), monkeypatch) for v in (SHORT_EMAIL, CONFLICT_EMAIL)]
    before = text_of(root, QUEUE)
    with opened(root) as store, monkeypatch.context() as patched:
        if at == "card":  # after the first card, before it is listed
            patched.setattr(cards.Cards, "flush", stop)
        else:
            patched.setattr(storage, "redact_file", stop)
        with pytest.raises(Stopped):
            scrub_queue(store, None, apply=True)
    assert text_of(root, QUEUE) == before
    with opened(root) as store:
        scrub_queue(store, None, apply=True)
        made = [p for p in (root / "vault").rglob("sensitivity/*/*.md")]
        whole = revealed(text_of(root, QUEUE), store)
    assert [q.id for q in _questions(root)] == ids
    assert len(made) == 2 and SHORT_EMAIL in whole and CONFLICT_EMAIL in whole


def test_a_violation_row_holds_no_name(tmp_path: Path) -> None:
    from athenaeum.field_constraints import guard_entity_field_constraints

    root = seed(tmp_path / "k", MAPPED)
    (root / "wiki" / "_schema").mkdir()
    (root / "wiki" / "_schema" / "field-constraints.md").write_text(
        "| Type | Field | Rule | Pattern |\n|---|---|---|---|\n| person | role | forbidden |  |\n"
    )
    meta = {"uid": "aaaa0009", "type": "person", "name": SHORT_EMAIL, "role": "x"}
    with opened(root) as store:
        ok, _ = guard_entity_field_constraints(
            store, "a.md", render_frontmatter(meta) + "\nBody.\n", meta, source="test"
        )
    assert not ok
    assert SHORT_EMAIL not in text_of(root, "_field_constraint_violations.jsonl")


def test_a_scrubbed_row_still_names_its_file(tmp_path: Path) -> None:
    from athenaeum.drops import find_drop

    root = seed(tmp_path / "k", MAPPED)
    ref = f"mail/{SHORT_EMAIL}.md"
    row = {"ts": "2026-12-30T04:24:09Z", "raw_ref": ref, "stage": "other", "excerpt": STREET}
    (root / "wiki" / "_drops.jsonl").write_text(json.dumps(row) + "\n")
    with opened(root) as store:
        found = scrub_queue(store, None, apply=True)
        drop = find_drop(store, ref)
    assert (found.total, found.left) == (1, 1)
    assert drop is not None and STREET not in drop.excerpt


def test_the_note_about_an_old_question_holds_no_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """And after a scrub no copy of the closed question keeps the doctor warning."""
    root = seed(tmp_path / "k", MAPPED)
    qid = _old_block(root, _item(_pair(SHORT_EMAIL), entity_name=CONFLICT_EMAIL,
        compiled_page=PERSON_PAGE), monkeypatch)
    _answer(root, qid, "The old desk is right.")
    notes = list((root / "raw" / "answers").glob("*.md"))
    assert notes
    for path in notes:
        assert CONFLICT_EMAIL not in path.read_text() and SHORT_EMAIL not in path.read_text()
    with opened(root) as store:
        scrub_queue(store, None, apply=True)
        assert doctor.check_queue_values(load_config(root), store).status == "ok"
    assert not {p for p in files_holding(root, CONFLICT_EMAIL) if p.startswith("wiki/")}


def test_a_remote_list_is_the_same_for_two_values(tmp_path: Path) -> None:
    """A question about a remote caller's own note, with a value in it."""
    from athenaeum.remote_policy import build_remote_policy

    policy = build_remote_policy(profile="remote", sensitive_reads=False)
    replies = []
    for index, word in enumerate((SHORT_EMAIL, "somebody.else@fooco.example.com")):
        root = seed(tmp_path / str(index), MAPPED)
        with opened(root) as store:
            pointer = QueuePrivacy(store, load_config(root)).text(SHORT_EMAIL)
        _escalate(root, _item(f"It is {word}, not {pointer}", conflicting_claims=word))
        server = _server(root, tmp_path / f"c{index}", transport="http", remote_policy=policy)
        listed = asyncio.run(server.call_tool("list_pending_decisions", {})).structured_content
        assert listed is not None
        replies.append(
            [(i["payload"]["description"], i.get("values_withheld")) for i in listed["items"]]
        )
    assert replies[0] == replies[1]
    assert replies[0][0][0].count("value withheld]") == 2


# -- the second review ---------------------------------------------------------------------

PHONE = "+1 415 555 0137"


@pytest.mark.parametrize("old", [False, True], ids=["new", "old"])
@pytest.mark.parametrize(
    "value",
    [
        f"Desk line\n{PHONE}",
        [f"Desk line\n{PHONE}", "x"],
        f"Desk line\r\n\t{PHONE}\nend",
        f"Desk\xa0\u2028{PHONE}",
    ],
    ids=["scalar", "list", "mixed", "other-escapes"],
)
def test_a_phone_after_an_escaped_break_is_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: Any, old: bool
) -> None:
    from athenaeum.corrections import EscalatedCorrection, parse_escalated_correction
    from athenaeum.remote_policy import build_remote_policy

    root = seed(tmp_path / "k", MAPPED)
    config = load_config(root)
    if old:
        _old_block(root, _correction(value), monkeypatch)
        policy = build_remote_policy(profile="remote", sensitive_reads=False)
        server = _server(root, tmp_path / "cache", transport="http", remote_policy=policy)
        for tool in ("list_pending_questions", "list_pending_decisions"):
            assert PHONE not in _call(server, tool)
        with opened(root) as store:
            assert doctor.check_queue_values(config, store).status == "warn"
            scrub_queue(store, None, apply=True)
            assert doctor.check_queue_values(config, store).status == "ok"
    else:
        _escalate(root, _correction(value))
    assert PHONE not in text_of(root, QUEUE)
    with opened(root) as store:
        whole = revealed(_questions(root)[0].description, store).replace(REVEALED_MARK, "")
    parsed = parse_escalated_correction(whole)
    assert isinstance(parsed, EscalatedCorrection) and parsed.value == value


@pytest.mark.parametrize("answer", ["reject", "ratify"])
def test_a_correction_whose_value_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    _escalate(root, _correction(f"write to {SHORT_EMAIL}"))
    for card in (root / "vault").rglob("sensitivity/*/*.md"):
        card.unlink()
    queue = root / "wiki" / QUEUE
    queue.write_text(queue.read_text().replace("- [ ]", "- [x]").rstrip() + f"\n\n{answer}\n")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    main(["ingest-answers", "--path", str(root)])
    left = _questions(root)
    if answer == "reject":
        assert left == []
    else:
        assert "the value withheld from this question could not be read" in left[0].raw_block
        assert "do not match" not in left[0].raw_block


def test_a_correction_that_was_changed_by_hand_is_still_not_rejected(tmp_path: Path) -> None:
    from athenaeum.corrections import withheld_correction_id

    description = _correction("one").description
    assert withheld_correction_id(description.replace("'one'", "'two'")) is None


def test_a_fold_question_keeps_an_all_digit_proposal_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import pending_merges
    from athenaeum.merge_resolution import resolve_merge, widen_questions_for

    number = "898594795127"
    monkeypatch.setattr(pending_merges, "_make_id", lambda *args, **kwargs: number)
    root = seed(tmp_path / "k", MAPPED)
    wiki = root / "wiki"
    for name, kind in (("canonical", None), ("old-a", "guideline"), ("old-b", "fact")):
        meta = {"uid": name, "type": "concept", "name": name}
        meta |= {"memory_class": kind} if kind else {}
        (wiki / f"{name}.md").write_text(render_frontmatter(meta) + "\nBody.\n")
    with opened(root) as store:
        merges = wiki / "_pending_merges.md"
        pending_merges.write_pending_merge(
            merges, store=store, merge_target_name="canonical",
            sources=[str(wiki / "old-a.md"), str(wiki / "old-b.md")], rationale="related",
            draft_merged_body="NEW\n", confidence=0.9, write_kind="fold-into-existing",
        )  # fmt: skip
        result = resolve_merge(merges, number, "approve", store=store)
        assert result["error_code"] == "fold_widen_impossible"
        assert len(widen_questions_for(wiki / QUEUE, number, "memory-class")) == 1
        assert scrub_queue(store, None, apply=True).total == 0
        assert doctor.check_queue_values(load_config(root), store).status == "ok"
        assert len(widen_questions_for(wiki / QUEUE, number, "memory-class")) == 1


def test_an_answer_that_must_wait_stops_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.answer_ingest import IngestAnswersReport, ingest_answers
    from athenaeum.storage import cards

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError("no")

    root = seed(tmp_path / "k", MAPPED)
    page = {"compiled_page": PERSON_PAGE}
    waits = _old_block(root, _item(_pair(SHORT_EMAIL), **page), monkeypatch)
    _escalate(root, _item("Another.\nPassage 1: \"p\"\nPassage 2: \"q\"", entity_name="B", **page))
    queue = root / "wiki" / QUEUE
    blocks = queue.read_text().replace("- [ ]", "- [x]").split("\n---\n")
    typed = "\n\nThe first is right.\n"
    queue.write_text("\n---\n".join(b.rstrip() + typed if "- [x]" in b else b for b in blocks))
    assert [q.answered for q in _questions(root)] == [True, True]
    with opened(root) as store:
        report = IngestAnswersReport()
        with monkeypatch.context() as patched:
            patched.setattr(cards.Cards, "put", refuse)
            assert ingest_answers(queue, store, config=load_config(root), report=report) == 1
        assert [q.id for q in _questions(root)] == [waits] and report.held == 1
        assert waits in report.could_not_apply[0] and SHORT_EMAIL not in str(report)
        assert ingest_answers(queue, store, config=load_config(root)) == 1
    assert _questions(root) == []


@pytest.mark.parametrize("scrubbed", [False, True], ids=["new", "old"])
def test_numbers_and_file_names_in_a_refused_page(tmp_path: Path, scrubbed: bool) -> None:
    from athenaeum.models import parse_frontmatter
    from athenaeum.wiki_write_guard import guard_entity_write_type

    session = "53edaffa-8151-4426-8633-3ee3bb5995cf"
    meta: dict[str, Any] = {
        "uid": "aaaa0009",
        "type": "nonsense",
        "phone": 14155550137.0,
        "numbers": {14155550138: "home"},
        "source": "calls/+1-415-555-0139.md",
        "ref": f"sessions/{session}.md",
        "size": 12.5,
    }
    text = render_frontmatter(meta) + "\nBody.\n"
    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        if scrubbed:
            (root / "wiki" / "_type_rejected").mkdir()
            (root / "wiki" / "_type_rejected" / "a.md").write_text(text)
            scrub_queue(store, None, apply=True)
        else:
            guard_entity_write_type(store, "a.md", text, meta, source="test")
    parked = text_of(root, "_type_rejected/a.md")
    assert not any(n in parked for n in ("4155550137", "4155550138", "555-0139"))
    fields, _ = parse_frontmatter(parked)
    assert fields["ref"] == meta["ref"] and fields["size"] == 12.5


# -- what a remote reply is made from ------------------------------------------------------

REMOTE_TOOLS = (*QUEUE_TOOLS, "list_axiom_audit", "scan_retraction_cascade")


def _remote_policy() -> Any:
    from athenaeum.remote_policy import build_remote_policy

    return build_remote_policy(profile="remote", sensitive_reads=True)


def _remote(root: Path, cache: Path) -> Any:
    return _server(root, cache, transport="http", remote_policy=_remote_policy())


def _structured(server: Any, tool: str, **args: Any) -> Any:
    return asyncio.run(server.call_tool(tool, args)).structured_content


def _timeless(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _timeless(v) for k, v in node.items() if k not in ("generated_at", "framed_at")}
    return [_timeless(v) for v in node] if isinstance(node, list) else node


def _queue_with(root: Path, value: str, monkeypatch: pytest.MonkeyPatch, *, old: bool) -> None:
    """Two questions and a merge that hold *value*; rows from before with *old*."""
    from athenaeum.pending_merges import write_pending_merge

    items = [
        _item(f"Differs.\nPassage 1: \"a\"\nPassage 2: \"It is {value}.\"", entity_name="A"),
        _item(f"Second: {value} " + "text " * 400, conflicting_claims=value, entity_name="B"),
    ]
    with monkeypatch.context() as patched:
        if old:
            patched.setattr(QueuePrivacy, "item", lambda self, item, **kwargs: item)
        _escalate(root, *items)
    page = root / "wiki" / "long.md"
    meta = {"uid": "aaaa0007", "type": "concept", "name": "Long"}
    page.write_text(render_frontmatter(meta) + "\n" + "word " * 20 + f"{value} " + "word " * 60)
    with opened(root) as store:
        write_pending_merge(
            root / "wiki" / "_pending_merges.md", store=store, merge_target_name="Acme",
            sources=[str(page), str(root / "wiki" / COMPANY_PAGE)], rationale=f"for {value}",
            draft_merged_body=f"{value} and more. " * 300, confidence=0.9,
        )  # fmt: skip


def _forget_queue(root: Path) -> None:
    for path in [*(root / "wiki").glob("_*"), root / "wiki" / "long.md"]:
        if path.is_file():
            path.unlink()


@pytest.mark.parametrize("old", [False, True], ids=["pointer", "old-row"])
def test_nothing_in_a_remote_reply_depends_on_the_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: bool
) -> None:
    from athenaeum.queue_ids import RemoteIds

    # A shown id is keyed, so it differs with the text. One for all of them leaves everything
    # else in the reply, the fingerprints made with the ids included, to be compared.
    monkeypatch.setattr(RemoteIds, "of", lambda self, stored, **kwargs: "rid-" + "a" * 24)
    root = seed(tmp_path / "k", MAPPED)
    replies = []
    right, wrong = SHORT_EMAIL, "somebody.else.with.a.long.name@another.example.com"
    with opened(root) as store:  # the value is known here
        known = QueuePrivacy(store, load_config(root)).text(right)
    for value in (right, wrong, right):
        _queue_with(root, value, monkeypatch, old=old)
        server = _remote(root, tmp_path / "cache")
        replies.append({tool: _timeless(_structured(server, tool)) for tool in REMOTE_TOOLS})
        text = json.dumps(replies[-1])
        assert value not in text and known.split(":")[2][:32] not in text
        assert text.count("value withheld]") > 5
        _forget_queue(root)
    assert replies[0] == replies[1] == replies[2]


def test_a_remote_listing_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    _queue_with(root, SHORT_EMAIL, monkeypatch, old=True)
    _structured(_server(root, tmp_path / "cache"), "list_pending_decisions")
    before = {p: p.read_bytes() for p in (root / "wiki").glob("_*") if p.is_file()}
    remote = _remote(root, tmp_path / "cache")
    for tool in QUEUE_TOOLS:
        _structured(remote, tool)
    assert {p: p.read_bytes() for p in (root / "wiki").glob("_*") if p.is_file()} == before


@pytest.mark.parametrize("old", [False, True], ids=["pointer", "old-row"])
@pytest.mark.parametrize("who", ["remote", "local", "before"])
def test_an_answer_may_name_the_fingerprint_its_caller_was_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: bool, who: str
) -> None:
    from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
    from athenaeum.decision_ids import stored_id
    from athenaeum.decisions import list_pending_decisions
    from athenaeum.queue_ids import make_key

    root = seed(tmp_path / "k", MAPPED)
    _queue_with(root, SHORT_EMAIL, monkeypatch, old=old)
    with opened(root) as store:
        make_key(store, load_config(root))
    if who == "before":  # what every caller was shown: the hash of the item as it is stored
        with opened(root) as store:
            items = list_pending_decisions(store)
    else:
        server = (_remote if who == "remote" else _server)(root, tmp_path / "cache")
        items = _structured(server, "list_pending_decisions")["items"]
    shown = [i for i in items if i["type"] == "question"]
    assert len(shown) == 2
    with opened(root) as store:
        for item, fingerprint in zip(
            shown, (shown[0]["fingerprint"], "sha256:" + "0" * 64), strict=True
        ):
            write_decision_answer(
                store,
                decision_id=item["id"],
                decision_type="question",
                verdict="The first is right.",
                shown_fingerprint=fingerprint,
            )
        outcomes = {o.decision_id: o for o in apply_decision_answers(store).outcomes}
        first, second = (stored_id(store, None, item["id"]) for item in shown)
    assert outcomes[first].applied
    assert outcomes[second].error_code == "stale"


def test_a_value_that_was_cut_short_is_withheld_too(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        view = remote_view(store, load_config(root))
        assert "desk" not in view("write to desk@priv…")
        assert "415" not in view({"rationale": "call +1 415 555…"})["rationale"]


def test_an_answer_through_a_server_without_sensitive_reads_names_what_it_showed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.remote_policy import build_remote_policy

    root = seed(tmp_path / "k", MAPPED)
    _queue_with(root, SHORT_EMAIL, monkeypatch, old=False)
    policy = build_remote_policy(sensitive_reads=False)
    server = _server(root, tmp_path / "cache", remote_policy=policy)
    items = _structured(server, "list_pending_decisions")["items"]
    (item, _) = [i for i in items if i["type"] == "question"]
    assert SHORT_EMAIL not in json.dumps(item) and "[sensitive:contact-details:" not in str(item)
    reply = _structured(
        server, "resolve_question", id=item["id"], answer="The first is right.",
        shown_fingerprint=item["fingerprint"],
    )  # fmt: skip
    assert reply["ok"] and reply["error_code"] is None


# -- the ids in a remote reply -------------------------------------------------------------


def _replies(server: Any) -> str:
    return json.dumps({tool: _structured(server, tool) for tool in REMOTE_TOOLS})


def _merge_named(root: Path, name: str, text: str) -> None:
    from athenaeum.pending_merges import write_pending_merge

    with opened(root) as store:
        write_pending_merge(
            root / "wiki" / "_pending_merges.md", store=store, merge_target_name=name,
            sources=[str(root / "wiki" / n) for n in (PERSON_PAGE, COMPANY_PAGE)],
            rationale=text, draft_merged_body=text, confidence=0.9,
        )  # fmt: skip


@pytest.mark.parametrize("state", ["old", "scrubbed", "new"])
def test_no_stored_id_is_in_a_remote_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    from athenaeum import pending_merges

    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:  # the key exists
        QueuePrivacy(store, load_config(root)).text(SHORT_EMAIL)
    asked = [
        _item(f"The note says {SHORT_EMAIL}.", entity_name=f"Desk {SHORT_EMAIL}"),
        _item(f"Another: {SHORT_EMAIL}.", entity_name="Desk"),
    ]
    with monkeypatch.context() as patched:
        if state != "new":
            patched.setattr(QueuePrivacy, "item", lambda self, item, **kwargs: item)
        _escalate(root, *asked)
    _merge_named(root, f"Desk {SHORT_EMAIL}", f"for {SHORT_EMAIL}")
    if state == "scrubbed":
        with opened(root) as store:
            scrub_queue(store, None, apply=True)
        from athenaeum.pending_merges_pii import scrub_pending_merges

        scrub_pending_merges(root / "wiki" / "_pending_merges.md", apply=True)
    server = _remote(root, tmp_path / "cache")
    reply = _replies(server)
    assert SHORT_EMAIL not in reply and reply.count('"rid-') > 8

    stored = {q.id for q in _questions(root)} | {
        m.id for m in pending_merges.parse_pending_merges(root / "wiki" / "_pending_merges.md")
    }
    assert len(stored) == 3
    assert not any(one in reply for one in stored)


def test_every_queue_item_gets_a_shown_id_and_keeps_its_own_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        QueuePrivacy(store, load_config(root)).text(SHORT_EMAIL)
    _escalate(root, _item("Nothing private."), _item(f"Write to {SHORT_EMAIL}."))
    _merge_named(root, "Acme", "plain")
    here = _structured(_server(root, tmp_path / "cache"), "list_pending_decisions")["items"]
    remote = _remote(root, tmp_path / "cache")
    there = _structured(remote, "list_pending_decisions")["items"]
    assert len(here) == len(there) == 3
    assert all(re.fullmatch("[0-9a-f]{12}", i["id"]) for i in here)
    assert all(re.fullmatch("rid-[a-p]{24}", i["id"]) for i in there)
    ids = {i["id"] for i in there}
    assert {i["context_bundle"]["id"] for i in there} == ids
    assert {i["id"] for i in _structured(remote, "queue_digest")["actionable_now"]} <= ids
    listed = _structured(remote, "list_pending_questions")["items"]
    listed += _structured(remote, "list_pending_merges")["result"]
    assert {i["id"] for i in listed} == ids
    # The order says nothing about the stored ids.
    assert [i["id"] for i in there] == sorted(ids)


def test_an_answer_may_name_either_id(tmp_path: Path) -> None:
    from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
    from athenaeum.decision_ids import stored_id

    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        QueuePrivacy(store, load_config(root)).text(SHORT_EMAIL)
    _escalate(root, *(_item(f"{n}: {SHORT_EMAIL}.", entity_name=n) for n in "ABC"))
    remote = _remote(root, tmp_path / "cache")
    items = _structured(remote, "list_pending_decisions")["items"]
    local = _server(root, tmp_path / "cache")
    reply = _structured(local, "resolve_question", id=items[0]["id"], answer="Yes.")
    assert reply["ok"] and re.fullmatch("[0-9a-f]{12}", reply["decision_id"])
    with opened(root) as store:
        path = write_decision_answer(
            store, decision_id=items[1]["id"], decision_type="question", verdict="Yes.",
            shown_fingerprint=items[1]["fingerprint"],
        )  # fmt: skip
        assert "rid-" not in path.name + path.read_text()
        outcome = {o.decision_id: o for o in apply_decision_answers(store).outcomes}
        kept = stored_id(store, None, items[1]["id"])
        assert outcome[kept].applied
        assert stored_id(store, None, kept) == kept
        unknown = "rid-" + "a" * 24
        assert stored_id(store, None, unknown) == unknown
    left = items[2]["id"]
    asked = ["decisions", "answer", "--path", str(root), "--id", left, "--type", "question"]
    assert main([*asked, "--answer", json.dumps({"verdict": "Yes."})]) in (0, None)
    assert [q for q in _questions(root) if not q.answered] == []
    assert not _structured(local, "resolve_question", id=unknown, answer="Yes.")["ok"]


def test_an_answer_here_to_a_server_without_sensitive_reads_shows_no_stored_id(
    tmp_path: Path,
) -> None:
    from athenaeum.remote_policy import build_remote_policy

    root = seed(tmp_path / "k", MAPPED)
    _escalate(root, _item(f"Write to {SHORT_EMAIL}."))
    stored = _questions(root)[0].id
    policy = build_remote_policy(sensitive_reads=False)
    server = _server(root, tmp_path / "cache", remote_policy=policy)
    item = _structured(server, "list_pending_questions")["items"][0]
    # A stored id names nothing here.
    refused = [
        _structured(server, "resolve_question", id=word, answer="Yes.")
        for word in (stored, "0a1b2c3d4e5f")
    ]
    assert refused[0] == refused[1] and refused[0]["error_code"] == "id_not_found"
    for expected in (True, False):  # the second time it is answered already
        reply = _structured(server, "resolve_question", id=item["id"], answer="Yes.")
        assert reply["ok"] is expected and stored not in json.dumps(reply)


def test_without_a_key_a_remote_listing_has_no_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    _old_block(root, _item(f"Write to {SHORT_EMAIL}."), monkeypatch)
    _merge_named(root, "Acme", "plain")
    before = {p for p in root.rglob("*") if p.is_file()}
    server = _remote(root, tmp_path / "cache")
    reply = _replies(server)
    items = _structured(server, "list_pending_decisions")["items"]
    assert [i["id"] for i in items] == [None, None] and "rid-" not in reply
    assert not re.search(r'(?<!:)(?<![0-9a-f])[0-9a-f]{12}"', reply)
    assert {p for p in root.rglob("*") if p.is_file()} == before


def test_a_decision_raised_from_elsewhere_gets_a_shown_id(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        QueuePrivacy(store, load_config(root)).text(SHORT_EMAIL)
    server = _remote(root, tmp_path / "cache")
    raised = _structured(
        server, "raise_decision", question=f"Is {SHORT_EMAIL} right?", context="It was seen."
    )
    stored = _questions(root)[0]
    listed = _structured(server, "list_pending_questions")["items"][0]
    assert raised["decision_id"] == listed["id"] != stored.id
    assert stored.id not in json.dumps(raised) and "Id salt" not in raised["raw_block"]
    assert "Id salt" in stored.raw_block


@pytest.mark.parametrize("old", [False, True], ids=["pointer", "old-row"])
def test_a_remote_caller_is_shown_the_stored_recommendation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: bool
) -> None:
    from athenaeum.decision_answers import current_fingerprints
    from athenaeum.decisions import collect_unframed_decisions
    from athenaeum.triage import _set_recommendation

    root = seed(tmp_path / "k", MAPPED)
    _queue_with(root, SHORT_EMAIL, monkeypatch, old=old)
    remote = _remote(root, tmp_path / "cache")
    rationales = (f"The note names {SHORT_EMAIL}.", "The page is older than the no…")
    with opened(root) as store:
        QueuePrivacy(store, load_config(root)).text(SHORT_EMAIL)
        asked = [i for i in collect_unframed_decisions(store) if i["type"] == "question"]
        for item, rationale in zip(asked, rationales, strict=True):
            recommendation = {
                "value": "The first.", "confidence": "high", "rationale": rationale,
                "evidence": [], "basis": [{"page": "long", "uid": "aaaa0007", "hash": "0a" * 32}],
                "ref": "",
            }  # fmt: skip
            assert _set_recommendation(store, item, recommendation)
        listed = _structured(remote, "list_pending_decisions")["items"]
        shown = [i for i in listed if i["type"] == "question"]
        given = sorted(i["presentation"]["recommendation"]["rationale"] for i in shown)
        assert given[1] == "The note names [sensitive:contact-details — value withheld]."
        assert given[0].startswith("(cut short") and "0a" * 32 not in json.dumps(shown)
        for item in shown:
            assert item["fingerprint"] in current_fingerprints(store, "question", item["id"])
    digest = _structured(remote, "queue_digest")
    assert sum(i["framed"] for i in digest["actionable_now"]) == 2


def test_a_correction_id_is_not_shown_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        QueuePrivacy(store, load_config(root)).text(SHORT_EMAIL)
    number = "0123456789abcdef"
    text = f"Field: x\nValue: {SHORT_EMAIL}\nCorrection ID: {number}"
    _old_block(root, _item(text, raw_ref=f"attribution-suspect:{'ab' * 8}"), monkeypatch)
    _old_block(root, _item(f"Suspect id: {'ab' * 8}", entity_name="B"), monkeypatch)
    reply = _replies(_remote(root, tmp_path / "cache"))
    assert number not in reply and "ab" * 8 not in reply
    assert "Correction ID: [id withheld]" in reply and "Suspect id: [id withheld]" in reply


def test_a_remote_digest_says_which_items_are_framed(tmp_path: Path) -> None:
    from athenaeum.queue_ids import make_key

    root = seed(tmp_path / "k", MAPPED)
    _escalate(root, _item("Nothing private."))
    with opened(root) as store:
        make_key(store, load_config(root))
    remote = _remote(root, tmp_path / "cache")
    for framed in (False, True):
        (item,) = _structured(remote, "queue_digest")["actionable_now"]
        assert item["framed"] is framed
        with opened(root) as store:
            list_pending_decisions(store)


@pytest.mark.parametrize(
    "text", ["a.canary@priv...", "a.canary…", "a.canary...", "+1 415…", "a.canary@priv…"]
)
def test_what_an_old_cut_left_of_a_value_is_withheld(tmp_path: Path, text: str) -> None:
    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        view = remote_view(store, load_config(root))
        shown = view({"rationale": f"Write to {text}"})["rationale"]
        assert "canary" not in shown and "415" not in shown and "value withheld]" in shown
        for plain in ("See notes.md…", "and so on...", "in 2024…", "the year…"):
            assert view({"rationale": plain})["rationale"] == plain


@pytest.mark.parametrize("backend", ["keyword", "fts5"])
def test_no_page_shows_the_id_of_an_answered_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """The question stays on the page as the source of a ratified value."""
    from athenaeum.queue_ids import make_key
    from athenaeum.search import get_backend

    fields = {"contact_note": {"shape": "scalar", "writers": ["somebody"]}}
    root = seed(tmp_path / "k", {**MAPPED, "librarian": {"corrections": {"fields": fields}}})
    stored = _old_block(root, _correction("write soon"), monkeypatch)
    cache = tmp_path / "cache"
    with opened(root) as store:
        make_key(store, load_config(root))
    queue = root / "wiki" / QUEUE
    queue.write_text(queue.read_text().replace("- [ ]", "- [x]").rstrip() + "\n\nratify\n")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    main(["ingest-answers", "--path", str(root)])
    page = root / "wiki" / COMPANY_PAGE
    note_name = f"question-answers/20240410T120000Z-{stored[:8]}.md"
    text = page.read_text() + (
        f"\n- 2024-04-10: parked observation attached (decision {stored}).[^1]\n\n"
        f"[^1]: {note_name}\n"
    )
    page.write_text(text)
    assert f"user:pending-question:{stored}" in text
    with opened(root) as store:
        get_backend("fts5").build_index(store, cache, config=load_config(root))

    remote = _server(
        root, cache, transport="http", remote_policy=_remote_policy(), search_backend=backend
    )
    entity = {"uid": COMPANY_UID, "entity_class": "company"}
    listing = {"entity_type": "company", "fields": ["field_sources"], "sort_key": "field_sources"}
    named = {"fields": "field_sources", "kind": "substring"}
    replies = [
        json.dumps(_structured(remote, "read_entity", **entity)),
        json.dumps(_structured(remote, "recall", query="Larkspur parked observation")),
        json.dumps(_structured(remote, "enumerate_entities", **listing)),
    ]
    assert all("[id withheld]" in reply and "rid-" not in reply for reply in replies)
    assert not any(stored[:8] in reply for reply in replies)
    named["value"] = stored
    listed = _structured(
        remote, "enumerate_entities", entity_type="company", predicates=[named]
    )
    assert listed["hits"] == []
    assert COMPANY_UID in _structured(remote, "recall", query=COMPANY_UID)["result"]

    local = _server(root, cache, search_backend=backend)
    assert stored in json.dumps(_structured(local, "read_entity", **entity))
    assert stored in _structured(local, "recall", query=stored)["result"]
    assert page.read_text() == text


def _with_every_id(root: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Put items of each kind into the queue of *root*, and give every id they have."""
    from athenaeum.comparator import CompareOutcome, page_from_text
    from athenaeum.pending_merges import parse_pending_merges
    from athenaeum.verdict_effects import build_coordinate_request, queue_coordinate_batch

    _old_block(root, _item(f"Write to {SHORT_EMAIL}."), monkeypatch)
    _old_block(root, _correction(f"write to {SHORT_EMAIL}"), monkeypatch)
    _merge_named(root, f"Desk {SHORT_EMAIL}", f"for {SHORT_EMAIL}")
    first, second = (
        page_from_text(n, f"---\nname: {n}\n---\nbody\n") for n in ("page-a", "page-b")
    )
    outcome = CompareOutcome(verdict="underdetermined", missing=["subject"])
    row = {
        "pair_key": "page-a+page-b",
        "request": build_coordinate_request(first, second, outcome),
        "conflict_type": "ambiguous",
    }
    with opened(root) as store:
        queue_coordinate_batch([row], store=store, config=None)
    merges = parse_pending_merges(root / "wiki" / "_pending_merges.md")
    texts = [q.raw_block + q.source for q in _questions(root)]
    ids = {q.id for q in _questions(root)} | {m.id for m in merges[1:]}
    ids |= set(re.findall(r"(?:Correction ID: |coordinate-batch:)([0-9a-f]+)", " ".join(texts)))
    assert len(ids) == 6
    return sorted(ids)


ID_TEXTS = (
    "{0}", "{0}.", "(proposal {0})", "coordinate-batch:{0}", "Correction ID: {0}",
    "attribution-suspect:{0}", "Suspect id: {0}", "user:pending-question:{0}", "decision {0}",
    "Earlier ruling on this pair ({0}):", "raw/answers/20240410T120000Z-question-{0}.md",
    "page-recompile-undo:{0}", "human-batch:{0}", "Value: vault:{0}", '"id": "{0}"', "id_{0}_x",
)  # fmt: skip


def test_what_comes_back_for_a_callers_text_says_nothing_about_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replies are the same from a store that holds the items and from one that does not."""
    import shutil

    from athenaeum.queue_ids import make_key
    from athenaeum.remote_policy import build_remote_policy

    holds, not_there = tmp_path / "a" / "k", tmp_path / "b" / "k"
    seed(holds, MAPPED)
    with opened(holds) as store:
        make_key(store, load_config(holds))
    _merge_named(holds, "Acme", "plain")  # both have the files of a queue
    shutil.copytree(holds, not_there, symlinks=True)
    ids = _with_every_id(holds, monkeypatch)
    words = " ".join(text.format(i) for text in ID_TEXTS for i in ids)

    def untimed(text: str) -> str:
        text = re.sub(r"\d{8}T\d{6}Z-[0-9a-f]{8}", "<note>", text)
        text = re.sub('"proposal_id": "rid-[a-p]{24}"', "<made with the time>", text)
        return re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+Z", "<time>", text)

    def replies(root: Path) -> dict[str, Any]:
        server = _remote(root, root.parent / "cache")
        # Answers are taken here only, also by a server that shows no private value.
        no_values = build_remote_policy(sensitive_reads=False)
        answers = _server(root, root.parent / "cache", remote_policy=no_values)
        found: dict[str, Any] = {}

        def ask(name: str, tool: str, to: Any = server, **arguments: Any) -> Any:
            reply = _structured(to, tool, **arguments)
            text = json.dumps(_timeless(reply), ensure_ascii=False).replace(str(root), "")
            found[name] = untimed(text)
            asked = str(arguments.get("query"))  # recall repeats it
            text = re.sub(  # and names words of it
                r'\\"([\w-]+)\\"', lambda word: "" if word[1] in asked else word[0], text
            )
            for form in (asked, asked.replace('"', '\\"'), repr(asked)):
                text = text.replace(json.dumps(form, ensure_ascii=False)[1:-1], "")
            assert [text[max(0, text.find(i) - 90) :][:130] for i in ids if i in text] == [], name
            return reply

        raised = set()
        for number, text in enumerate((words, *(t.format(ids[0]) for t in ID_TEXTS))):
            said = {"question": f"Is {text} it?", "context": text, "entity": f"E{number} {ids[1]}"}
            raised.add(ask(f"raise {number}", "raise_decision", **said)["decision_id"])
        for number, stored in enumerate(ids):  # as the engine writes a question about a merge
            text = f"Human-approved fold (proposal {stored}) into 'x' found incompatible values."
            said = {"question": f"What should 'x' take for its 'y' coordinate? {number}"}
            raised.add(ask(f"fold {number}", "raise_decision", context=text, **said)["decision_id"])
            confirmed = dict.fromkeys(("raiser", "repo", "issue_ref", "alternative"), stored)
            confirmed |= {"narrowed_scope": text, "implemented_behavior": text}
            ask(f"confirm {number}", "raise_decision", kind="confirmation", **confirmed)
            for tool, answer in (
                ("resolve_question", {"answer": "Yes."}),
                ("resolve_merge", {"decision": "reject"}),
                ("review_audit_item", {"human_verdict": "agree"}),
            ):
                ask(f"{tool} {number}", tool, to=answers, id=stored, **answer)
        assert None not in raised
        for name, about in (("tag", ids[0]), ("subject_uid", ids[0]), ("type", "person")):
            rule = {"verdict": "never", name: about, "rationale": words}
            ask(f"rule {name}", "set_capture_rule", **rule)
            ask(f"rule {name} again", "set_capture_rule", **rule)
        for tool in ("list_pending_questions", "list_pending_decisions"):
            items = _structured(server, tool, limit=200)["items"]
            own = [_timeless(i) for i in items if i["id"] in raised]
            assert len(own) == len(raised)
            assert "rid-" not in re.sub('"id": "rid-[a-p]{24}"', "", json.dumps(own))
            found[tool] = untimed(json.dumps(own))
        ask("remember", "remember", content=f"Ada Quill said: {words}")
        ask("recall", "recall", query=f"Ada Quill {words}")
        with monkeypatch.context() as patched:
            merged = {"# Ada Quill": f"She said: {words}"}
            assert compile_store(root, Model({}, merge=merged), patched) == 0
        assert ids[0] in (root / "wiki" / PERSON_PAGE).read_text()
        ask("page", "read_entity", uid=PERSON_UID, entity_class="person")
        ask("found", "recall", query=f"Ada Quill said {ids[0]}")
        listing = {"entity_type": "person", "fields": ["field_sources", "sources"]}
        ask("listed", "enumerate_entities", **listing)
        return found

    first, second = replies(holds), replies(not_there)
    assert first.keys() == second.keys()
    for name, reply in first.items():
        assert reply == second[name], name


def test_a_long_word_takes_no_long_time(tmp_path: Path) -> None:
    import time

    from athenaeum.queue_privacy import without_cut_values
    from athenaeum.shown_text import text_view

    for piece in ("a", "a.", "1 ", "a@", "a…", "a.b…", "0", "...", "(proposal a"):
        text = piece * (200_000 // len(piece)) + "z"
        started = time.process_time()
        without_cut_values(text)
        text_view(text)
        assert time.process_time() - started < 5, piece


def test_the_uid_of_a_page_stays_in_a_text() -> None:
    from athenaeum.shown_text import text_view
    from athenaeum.storage.markers import pointer_text

    uid, old, marker = "0123456789abcdef", "aaaa0001", "[id withheld]"
    for text in (
        "See [[{}]] and [[{}|Ada]].", "wiki/{}-ada-quill.md", "wiki/{}.md", "comparator:{}+{}",
        'Target: {{"uid": "{}"}}', "Target: {{'uid': '{}'}}", "uid: {}", "uid={}", "{}-3d-print",
    ):  # fmt: skip
        for one in (uid, old):
            assert text_view(text.format(one, one)) == text.format(one, one)
    for text in ("{}", "Correction ID: {}", "({})", "x {}.", "fold_body_undo: {}-0a1b2c3d"):
        assert text_view(text.format(uid)) == text.format(marker)
    for text in ("[[{}]]", "uid: {}", "{}-ada.md", "{}+{}"):
        assert text_view(text.format(*[uid[:12]] * 2)) == text.format(marker, marker)
    page = {"uid": uid, "parent": uid, "id": uid, "refines": uid[:12], "supersedes": [uid, "x"]}
    assert text_view(page) == {**page, "id": marker, "refines": marker}
    numbers = {"a": 123456789012, "b": 12345678901, "c": True, "d": 1.5}
    assert text_view(numbers) == {**numbers, "a": marker}
    pointer = pointer_text("contact-details", "0123456789abcdef" * 2)
    assert text_view(f"Reach {pointer}, {uid}.") == f"Reach {pointer}, {marker}."


@pytest.mark.parametrize("old_index", [False, True], ids=["new-index", "old-index"])
@pytest.mark.parametrize("backend", ["keyword", "fts5"])
def test_a_search_looks_at_the_pages_as_they_are_shown(
    tmp_path: Path, backend: str, old_index: bool
) -> None:
    import sqlite3

    from athenaeum.search import FTS5Backend, get_backend

    stored, long = "f0cf8c529f7d", "0c4d5e6f7a8b9c1d"
    pointer = "0123456789abcdef" * 2
    root = seed(tmp_path / "k", MAPPED)
    page = root / "wiki" / COMPANY_PAGE
    page.write_text(
        page.read_text().replace(
            "name: Larkspur Press", f"name: Larkspur Press\ntags: ['{stored}']"
        )
        + f"\nMoved (decision {stored}). Correction ID: {long}, "
        f"[sensitive:contact-details:{pointer}"
        " \u2014 value withheld; read this page with include_sensitive=true to resolve]\n"
        f"{'word ' * 760}{stored}\n\n[^1]: question-answers/20240410T120000Z-{stored[:8]}.md\n"
    )
    cache = tmp_path / "cache"
    with opened(root) as store:
        get_backend("fts5").build_index(store, cache, config=load_config(root))
    if old_index:
        index = sqlite3.connect(cache / "wiki-index.db")
        index.execute(f"PRAGMA user_version = {FTS5Backend._VERSION_WITHOUT_SHOWN}")
        index.commit()
        index.close()
    remote = _server(
        root, cache, transport="http", remote_policy=_remote_policy(), search_backend=backend
    )

    def found(server: Any, query: str) -> bool:
        return COMPANY_UID in _structured(server, "recall", query=query)["result"]

    local = _server(root, cache, search_backend=backend)
    for word in (stored, long):
        assert found(local, word) and not found(remote, word)
    assert found(remote, "Larkspur Press") and found(remote, "moved words")
    if backend == "fts5":
        assert not found(remote, pointer) and found(remote, "withheld") == found(local, "withheld")


def test_a_page_with_an_id_is_embedded_as_it_is_shown() -> None:
    from athenaeum.models import parse_frontmatter
    from athenaeum.search import VectorBackend, _index_hash

    documents: list[str] = []

    class Collection:
        def add(self, ids: Any, documents: Any, metadatas: Any, seen: Any = documents) -> None:
            seen.extend(documents)

    def record(text: str) -> tuple[Any, ...]:
        return "a.md", Path("a.md"), "", text, parse_frontmatter(text)[0], ("", "")

    texts = [f"---\nname: A\n---\n\nMoved (decision {i}).\n" for i in ("f0cf8c529f7d", "a1" * 6)]
    VectorBackend()._add_records(Collection(), [record(text) for text in texts])
    assert documents[0] == documents[1] and "f0cf8c529f7d" not in documents[0]
    plain = "Nothing to leave out."
    assert _index_hash(plain.encode(), plain) == hashlib.sha256(plain.encode()).hexdigest()
    assert _index_hash(texts[0].encode(), texts[0]) != hashlib.sha256(texts[0].encode()).hexdigest()


def test_an_index_from_before_is_not_asked_for_a_remote_caller(tmp_path: Path) -> None:
    import sqlite3

    from athenaeum.search import DegradedIndexError, FTS5Backend, backend_for_shown_pages
    from athenaeum.search import get_backend as backend

    root, cache = seed(tmp_path / "k", MAPPED), tmp_path / "cache"
    assert backend_for_shown_pages("fts5", cache) == "fts5"  # none yet: it finds nothing
    with opened(root) as store:
        backend("fts5").build_index(store, cache, config=load_config(root))
    (cache / "wiki-vectors").mkdir()
    (cache / "wiki-vectors" / "chroma.sqlite3").touch()
    manifest = cache / "vector-manifest.json"
    manifest.write_text(json.dumps({"version": 4, "hashes": {}}))
    assert backend_for_shown_pages("vector", cache) == "fts5"
    manifest.write_text(json.dumps({"version": 5, "hashes": {}, "embedded_as_shown": True}))
    assert backend_for_shown_pages("vector", cache) == "vector"
    index = sqlite3.connect(cache / "wiki-index.db")
    index.execute("PRAGMA user_version = 6")
    index.commit()
    index.close()
    assert backend_for_shown_pages("fts5", cache) == "keyword"
    with pytest.raises(DegradedIndexError):
        FTS5Backend().query("Larkspur", cache, as_shown=True)


def test_a_folder_with_a_long_number_in_its_name_is_cut_off(tmp_path: Path) -> None:
    from athenaeum.decision_answers import current_fingerprints

    root = seed(tmp_path / "0123456789abcdef0123" / "k", MAPPED)
    _merge_named(root, "Acme", "plain")
    with opened(root) as store:
        QueuePrivacy(store, load_config(root)).text(SHORT_EMAIL)
        remote = _remote(root, tmp_path / "cache")
        (item,) = _structured(remote, "list_pending_decisions")["items"]
        text = json.dumps(item)
        assert "0123456789abcdef0123" not in text and "id withheld" not in text
        assert f"wiki/{COMPANY_PAGE}" in text
        assert item["fingerprint"] in current_fingerprints(store, "merge", item["id"])


def _rule_kinds(server: Any) -> list[Any]:
    items = _structured(server, "list_pending_decisions")["items"]
    return [i["payload"]["rule"]["type"] for i in items if i["type"] == "relevance-policy-edit"]


@pytest.mark.parametrize("verdict", ["approve", "reject"])
def test_a_proposed_rule_gets_one_reply_and_is_listed_here_only(
    tmp_path: Path, verdict: str
) -> None:
    """A remote caller has the reply; nothing else it sees changes, before the answer or after."""
    from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
    from athenaeum.relevance_policy_edit import file_rule_edit_proposal, list_pending_proposals

    root = seed(tmp_path / "k", MAPPED)
    _escalate(root, _item("Second: which is right?", entity_name="B"))
    remote, local = _remote(root, tmp_path / "cache"), _server(root, tmp_path / "cache")

    def seen() -> list[Any]:
        return [_timeless(_structured(remote, tool)) for tool in QUEUE_TOOLS]

    def proposed(kind: str) -> dict[str, Any]:
        reply = _structured(remote, "set_capture_rule", verdict="never", type=kind)
        assert reply.pop("rule")["type"] == kind
        return dict(reply)

    before = seen()
    with opened(root) as store:
        file_rule_edit_proposal(store, "never", "company")
    replies = [proposed(kind) for kind in ("person", "company", "person")]
    assert seen() == before
    assert sorted(_rule_kinds(local)) == ["company", "person"]  # one for each rule
    listed = _structured(local, "list_pending_decisions")["items"]
    shown = {item["id"]: item["fingerprint"] for item in listed}
    with opened(root) as store:
        ids = [
            next(r["id"] for r in list_pending_proposals(store) if r["rule"]["type"] == kind)
            for kind in ("person", "company")
        ]
        for one in ids:
            write_decision_answer(
                store,
                decision_id=one,
                decision_type="relevance-policy-edit",
                verdict=verdict,
                shown_fingerprint=shown[one],
            )
            outcomes = {o.decision_id: o for o in apply_decision_answers(store).outcomes}
            assert outcomes[one].applied, outcomes[one].message
        assert list_pending_proposals(store, each=True) == []
    replies += [proposed(kind) for kind in ("person", "company")]
    assert seen() == before
    assert replies == replies[:1] * 5 and replies[0]["mode"] == "proposed"
    # The policy ends with the last rule that was approved: nobody is asked for it again.
    assert _rule_kinds(local) == (["person"] if verdict == "approve" else ["person", "company"])


def test_one_proposed_rule_from_elsewhere_is_offered_at_a_time(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    remote, local = _remote(root, tmp_path / "cache"), _server(root, tmp_path / "cache")
    for kind in ("person", "company", "concept"):
        assert _structured(remote, "set_capture_rule", verdict="never", type=kind)["ok"]
    _escalate(root, _item("Second: which is right?", entity_name="B"))
    digest = _structured(local, "queue_digest")
    offered = [item["type"] for item in digest["actionable_now"]]
    assert sorted(offered) == ["question", "relevance-policy-edit"]
    assert digest["by_type"]["relevance-policy-edit"] == 3


def test_remote_callers_file_only_so_many_proposals_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import relevance_policy_edit as edits

    assert edits.MAX_REMOTE_PROPOSALS_A_DAY == 200
    monkeypatch.setattr(edits, "MAX_REMOTE_PROPOSALS_A_DAY", 5)
    root = seed(tmp_path / "k", MAPPED)
    with opened(root) as store:
        edits.file_rule_edit_proposal(store, "never", "person")  # the owner's does not count
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        edits.file_rule_edit_proposal(store, "never", "person", remote=True, now=yesterday)
    remote = _remote(root, tmp_path / "cache")
    kinds = ["person", "company", "person", "person", "company", "person", "company"]
    replies = [
        _structured(remote, "set_capture_rule", verdict="never", type=kind) for kind in kinds
    ]
    assert [reply["ok"] for reply in replies] == [True] * 5 + [False] * 2
    assert replies[5] == replies[6] and replies[5]["error_code"] == "daily_limit"
    with opened(root) as store:
        assert len(edits.list_pending_proposals(store, each=True)) == 7
        assert edits.file_rule_edit_proposal(store, "always", "company")[1]


def test_the_path_of_a_page_survives_a_long_number_in_a_folder(tmp_path: Path) -> None:
    root = seed(tmp_path / "0123456789abcdef0123" / "k", MAPPED)
    remote = _remote(root, tmp_path / "cache")
    entity = _structured(remote, "read_entity", uid=COMPANY_UID, entity_class="company")
    assert json.loads(entity["result"])["page_path"] == f"wiki/{COMPANY_PAGE}"


def test_a_note_does_not_build_the_whole_index_again(tmp_path: Path) -> None:
    import sqlite3

    from athenaeum import index_rebuild_marker
    from athenaeum.search import get_backend

    root, cache = seed(tmp_path / "k", MAPPED), tmp_path / "cache"
    with opened(root) as store:
        get_backend("fts5").build_index(store, cache, config=load_config(root))
    index = sqlite3.connect(cache / "wiki-index.db")
    index.execute("PRAGMA user_version = 7")
    index.commit()
    local = _server(root, cache, search_backend="fts5")
    assert "Saved to" in _structured(local, "remember", content="Larkspur moved.")["result"]
    assert index.execute("PRAGMA user_version").fetchone()[0] == 7
    index.close()
    assert index_rebuild_marker.read_marker(cache) is not None


def test_a_listing_asks_the_servers_own_rule_for_each_private_place(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    _escalate(root, _item(_pair(SHORT_EMAIL)))
    assert SHORT_EMAIL not in text_of(root, QUEUE)
    asked: list[str] = []
    for may in (True, False):
        def allowed(place: str, may: bool = may) -> bool:
            asked.append(place)
            return may

        with opened(root) as store:
            found = list_pending_decisions(
                store, include_sensitive=True, vault_read_allowed=allowed
            )
        assert (SHORT_EMAIL in json.dumps(found)) is may
    assert asked
