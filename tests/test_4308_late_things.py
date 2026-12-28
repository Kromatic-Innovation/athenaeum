# SPDX-License-Identifier: Apache-2.0
"""A new thing first named late in a long note gets a page or a question (athenaeum#4308)."""

from __future__ import annotations

import json
import re
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import config as config_module
from athenaeum import embedding, tiers
from athenaeum.config import resolve_classify_note_chars
from athenaeum.librarian import run
from athenaeum.models import EntityAction
from tests import test_batch_mode
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _seed_root,
    _store_over,
)

_THING = "The Thornhollow programme opens a second workshop in May."
_EARLY = "The Marrowgate programme closed its books."
_LINE = "Item {}: nothing settled on this one yet, so it moves to the next call."
#: An answer that stops at the output limit.
_CUT_OFF = "cut off"
_BOTH = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])


def note_with(at: int, thing: str = _THING, *, start: str = _EARLY, length: int = 0) -> str:
    """An invented note whose *thing* starts at the first paragraph past *at*."""
    text = f"Call notes. {start}\n\n"
    n = 0
    while len(text) < at:
        n += 1
        text += _LINE.format(n) + "\n\n"
    text += thing + "\n\n"
    while len(text) < length:
        n += 1
        text += _LINE.format(n) + "\n\n"
    return text


def respond(params: dict[str, Any]) -> str:
    """Names every ``<Name> programme`` it is shown, and writes what it is asked for."""
    content = params["messages"][0]["content"]
    if "## Existing page content" in content:
        return '{"ops": [{"op": "append_section", "text": "Merged."}]}'
    if "## Entity to create" in content:
        name = re.search(r"^Name: (.+)$", content, re.MULTILINE)
        assert name is not None
        said = content.split("<user_document>")[1].split("</user_document>")[0]
        return f"# {name[1]}\n\n{said.strip()}"
    if "## Valid entity types" not in content:
        return "[]"
    shown = document(content)
    return json.dumps(
        [
            {
                "name": f"{m[2]} Programme",
                "entity_type": "concept",
                "tags": [],
                "access": "internal",
                "observations": m[0],
            }
            for m in re.finditer(r"(The (\w+) programme [^.]*\.)", shown)
        ]
    )


def document(content: str) -> str:
    return content.split("<user_document>\n")[1].split("\n</user_document>")[0]


def _config(value: Any) -> dict[str, Any]:
    return {"librarian": {"classify_note_chars": value}}


class Outcome:
    def __init__(self, root: Path, requests: list[dict[str, Any]]) -> None:
        self.root = root
        self.requests = requests
        self.classified = [
            document(r["messages"][0]["content"])
            for r in requests
            if "## Valid entity types" in r["messages"][0]["content"]
        ]
        self.pages = "\n".join(
            p.read_text() for p in (root / "wiki").glob("*.md") if not p.name.startswith("_")
        )
        asked = root / "wiki" / "_pending_questions.md"
        self.asked = asked.read_text() if asked.exists() else ""


def compile_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    note: str,
    batch: bool,
    read: int | None = None,
    *,
    answer: Any = respond,
    config: str = "",
    pages: dict[str, str] | None = None,
    schema: dict[str, str] | None = None,
    suffix: str = ".md",
    run_args: dict[str, Any] | None = None,
) -> Outcome:
    _clean_env(monkeypatch)
    monkeypatch.setattr(embedding, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(embedding, "_EF_LOADED", True)
    root = _seed_root(tmp_path, "kb", [note])
    (raw,) = (root / "raw" / "sessions").glob("*.md")
    raw.rename(raw.with_suffix(suffix))
    if read is not None:
        config += f"librarian:\n  classify_note_chars: {read}\n"
    if config:
        (root / "athenaeum.yaml").write_text(config)
    for name, text in (schema or {}).items():
        (root / "wiki" / "_schema").mkdir(exist_ok=True)
        (root / "wiki" / "_schema" / name).write_text(text)
    for name, text in (pages or {}).items():
        (root / "wiki" / name).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "seed"], cwd=root, check=True)
    requests: list[dict[str, Any]] = []

    def answered(params: dict[str, Any]) -> str:
        requests.append(params)
        return answer(params)

    client = _FakeClient(answered)
    real_msg = test_batch_mode._msg
    monkeypatch.setattr(
        test_batch_mode,
        "_msg",
        lambda text, **kw: (
            real_msg('[{"name": "Cut"', stop_reason="max_tokens")
            if text == _CUT_OFF
            else real_msg(text, **kw)
        ),
    )
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    assert run(_store_over(root), batch_mode=batch, **(run_args or {})) == 0
    return Outcome(root, requests)


@_BOTH
def test_a_new_thing_at_character_eight_thousand_gets_a_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = note_with(8000)
    assert note.index(_THING) >= 8000

    out = compile_note(tmp_path, monkeypatch, note, batch, 12000)

    assert _THING in out.pages
    assert len(out.classified) == 1 and out.asked == ""


@_BOTH
def test_a_new_thing_past_the_limit_is_in_the_one_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    out = compile_note(tmp_path, monkeypatch, note_with(16000), batch, 12000)

    assert len(out.classified) == 1 and len(out.classified[0]) <= 12000
    assert _THING not in out.classified[0] and _THING not in out.pages
    assert out.asked.count(_THING) == 1
    assert len(re.findall(r"(?m)^## ", out.asked)) == 1


@_BOTH
def test_every_character_is_either_read_or_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    out = compile_note(tmp_path, monkeypatch, note_with(16000), batch, 12000)

    lines = [line for line in note_with(16000).splitlines() if line.strip()]
    for line in lines:
        assert (line in out.classified[0]) != (line in out.asked), line


@_BOTH
@pytest.mark.parametrize("read", [None, 4000, 100])
def test_the_default_sends_and_asks_what_it_did_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, read: int | None
) -> None:
    note = note_with(8000)

    out = compile_note(tmp_path, monkeypatch, note, batch, read)

    assert out.classified == [note[:4000]]
    assert out.asked == "" and _THING not in out.pages


@_BOTH
def test_a_note_of_four_thousand_characters_is_the_same_at_any_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = note_with(3000)[:4000].ljust(4000, ".")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    before = compile_note(tmp_path / "a", monkeypatch, note, batch)
    after = compile_note(tmp_path / "b", monkeypatch, note, batch, 12000)

    assert before.requests == after.requests and before.classified == [note]
    assert before.asked == after.asked == ""
    assert sorted(p.name.split("-", 1)[-1] for p in (before.root / "wiki").glob("*.md")) == sorted(
        p.name.split("-", 1)[-1] for p in (after.root / "wiki").glob("*.md")
    )


@_BOTH
def test_a_junk_note_raises_no_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    log = note_with(20000, "Build step done.", start="Build log.")

    out = compile_note(tmp_path, monkeypatch, log, batch, 12000)

    assert len(out.classified) == 1 and out.asked == ""


_DISCARD = {"config": "storage:\n  routes:\n    - page_type: concept\n      to: []\n"}
_NEVER = {
    "schema": {
        "relevance-policy.md": "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n"
        "| never | concept | | |\n"
    }
}


@_BOTH
@pytest.mark.parametrize("dropped", [_DISCARD, _NEVER], ids=["discarded-type", "low-relevance"])
def test_a_note_whose_things_are_all_dropped_raises_no_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, dropped: dict[str, Any]
) -> None:
    out = compile_note(tmp_path, monkeypatch, note_with(16000), batch, 12000, **dropped)

    assert len(out.classified) == 1
    assert "Marrowgate" not in out.pages and out.asked == ""


def _person(name: str, uid: str = "zq000001") -> dict[str, str]:
    return {
        f"{uid}-person.md": f"---\nuid: {uid}\ntype: person\nname: {name}\n"
        f"access: internal\n---\n\n# {name}\n\nOriginal body line.\n"
    }


def _claims_about(uid: str, fact: str) -> Any:
    """Answers like :func:`respond`, plus a claim about *uid* where *fact* is shown."""

    def answer(params: dict[str, Any]) -> str:
        content = params["messages"][0]["content"]
        said = respond(params)
        if "## Valid entity types" not in content or fact not in document(content):
            return said
        claim = {"candidate_uid": uid, "observations": fact}
        return json.dumps([*json.loads(said), claim])

    return answer


@_BOTH
def test_an_owner_only_note_raises_no_question_about_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    fact = "Quillon Vastrade prefers morning calls."
    note = "---\nowner_only: true\n---\n\n" + note_with(16000, start=fact)

    out = compile_note(
        tmp_path,
        monkeypatch,
        note,
        batch,
        12000,
        answer=_claims_about("zq000001", fact),
        config="owner:\n  uid: zq000001\n",
        pages=_person("Quillon Vastrade"),
    )

    assert "Merged." in out.pages  # the owner's page did get something
    assert out.asked == ""


@_BOTH
def test_a_file_of_machine_records_raises_no_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    records = "\n".join(
        json.dumps({"text": line}) for line in note_with(16000).splitlines() if line
    )

    out = compile_note(tmp_path, monkeypatch, records, batch, 12000, suffix=".jsonl")

    assert "Marrowgate" in out.pages and out.asked == ""


@_BOTH
@pytest.mark.parametrize("access", ["confidential", "personal", "secret", "[internal]"])
def test_a_note_of_stricter_access_is_named_and_not_quoted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, access: str
) -> None:
    note = f"---\naccess: {access}\n---\n\n" + note_with(16000)

    out = compile_note(tmp_path, monkeypatch, note, batch, 12000)

    unread = tiers.unread_passages(note, _config(12000))
    assert _THING not in out.asked and "nothing settled" not in out.asked
    assert "Marrowgate" not in out.asked
    assert "The note was raw/sessions/" in out.asked
    assert f"{sum(len(text) for _at, text in unread):,} characters" in out.asked


@pytest.mark.parametrize(
    ("front", "stricter"),
    [
        ("", False),
        ("---\ntags: [a]\n---\n\n", False),
        ("---\naccess: open\n---\n\n", False),
        ("---\naccess: Internal\n---\n\n", False),
        ("---\naccess: confidential\n---\n\n", True),
        ("---\naccess: personal\n---\n\n", True),
        ("---\naccess: something\n---\n\n", True),
        ("---\naccess: [open]\n---\n\n", True),
        ("---\naccess: confidential\nname: a: b\n---\n\n", True),
    ],
)
def test_which_notes_ask_for_a_stricter_access(front: str, stricter: bool) -> None:
    assert tiers.access_is_stricter_than_default(front + "Text.") is stricter


def test_a_withheld_question_leaves_out_unread_passages_about_pages_too() -> None:
    (question,) = tiers.left_out_escalations(
        [_update("Marrowgate")],
        {"Marrowgate": [(9, "Read passage."), (90, "Unread passage.")]},
        "s/n.md",
        unread=[(90, "Unread passage."), (120, "Another one.")],
        withhold_unread=True,
    )

    assert "Read passage." in question.description
    assert "Unread passage." not in question.description
    assert "Another one." not in question.description
    assert "27 characters" in question.description


@_BOTH
def test_a_person_read_in_the_first_call_costs_no_second_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = note_with(8000, "Quillon Vastrade starts as treasurer in May.")
    pages = _person("Quillon Vastrade")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    default = compile_note(tmp_path / "a", monkeypatch, note, batch, pages=pages)
    wide = compile_note(tmp_path / "b", monkeypatch, note, batch, 12000, pages=pages)

    assert len(default.classified) == 2 and len(wide.classified) == 1


@_BOTH
def test_a_thing_named_without_a_fact_gets_the_passage_that_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = note_with(8000, "The Thornhollow Programme opens a second workshop.")

    def named(params: dict[str, Any]) -> str:
        if "## Valid entity types" not in params["messages"][0]["content"]:
            return respond(params)
        item = {"name": "Thornhollow Programme", "entity_type": "concept", "tags": []}
        return json.dumps([{**item, "access": "internal", "observations": ""}])

    out = compile_note(tmp_path, monkeypatch, note, batch, 12000, answer=named)

    assert "opens a second workshop" in out.pages


@pytest.mark.parametrize(
    ("value", "chars"),
    [
        (12000, 12000),
        (4000, 4000),
        (0, 4000),
        (-1, 4000),
        (99999, 20000),
        (True, 4000),
        ("12000", 4000),
        (None, 4000),
    ],
)
def test_the_setting_is_held_between_its_limits(value: Any, chars: int) -> None:
    assert resolve_classify_note_chars(_config(value)) == chars


def test_the_setting_defaults_without_a_config() -> None:
    assert resolve_classify_note_chars(None) == resolve_classify_note_chars({}) == 4000


@pytest.mark.parametrize("value", [12000.0, "12,000", "12000", True, 0, 99999, 4000.0])
def test_a_setting_not_used_as_written_says_so_once(
    value: Any, caplog: pytest.LogCaptureFixture
) -> None:
    config_module._warn_classify_note_chars.cache_clear()

    used = {resolve_classify_note_chars(_config(value)) for _ in range(3)}

    (record,) = caplog.records
    assert repr(value) in record.getMessage() and str(*used) in record.getMessage()


def test_a_setting_used_as_written_says_nothing(caplog: pytest.LogCaptureFixture) -> None:
    config_module._warn_classify_note_chars.cache_clear()

    for value in (4000, 12000, 20000, None):
        resolve_classify_note_chars(_config(value))

    assert caplog.records == []


_NOTES = {
    "paragraphs": note_with(16000),
    "one-run": "x" * 30000,
    "one-paragraph": "word " * 6000,
    "decomposed": "Cafe\u0301 " * 4000,
}


@pytest.mark.parametrize("note", _NOTES.values(), ids=_NOTES)
def test_what_is_read_and_what_is_left_make_up_the_note(note: str) -> None:
    config = _config(12000)
    whole = unicodedata.normalize("NFC", note)

    shown = tiers.classify_text(note, config)
    left = tiers.unread_passages(note, config)

    assert 11000 <= len(shown) <= 12000
    assert shown + "".join(text for _at, text in left) == whole
    assert all(whole.startswith(text, at) for at, text in left)


@pytest.mark.parametrize("note", _NOTES.values(), ids=_NOTES)
@pytest.mark.parametrize("read", range(4001, 5002, 100))
def test_a_higher_setting_never_reads_less_than_the_default(note: str, read: int) -> None:
    default = unicodedata.normalize("NFC", tiers.classify_text(note, None))

    shown = tiers.classify_text(note, _config(read))
    left = tiers.unread_passages(note, _config(read))

    # The default may cut between a letter and its accent, so not its last character.
    assert shown.startswith(default[:-1]) and len(default) <= len(shown) <= read
    assert left[0][0] <= len(shown)


@pytest.mark.parametrize("read", [None, 12000])
def test_a_person_late_in_decomposed_text_is_read_or_asked_about(read: int | None) -> None:
    config = _config(read)
    name = "Zoe\u0301 Vastrade"
    for at in range(3000, 14000, 250):
        note = (
            "Cafe\u0301 e\u0301te\u0301. " * (at // 14) + f"\n\n{name} resigned.\n\n" + "x " * 9000
        )
        composed = unicodedata.normalize("NFC", f"{name} resigned.")

        passages, _uids, _left = tiers.late_person_passages(
            note,
            [("u", unicodedata.normalize("NFC", name), ())],
            tiers.classify_read_end(note, config),
        )

        shown = unicodedata.normalize("NFC", tiers.classify_text(note, config))
        assert composed in shown or composed in passages, at


@_BOTH
def test_a_passage_of_decomposed_text_is_asked_about_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    page = {
        "acme1234-acme-corp.md": "---\nuid: acme1234\ntype: company\nname: Acme Corp\n"
        "access: internal\n---\n\n# Acme Corp\n\nOriginal body line.\n"
    }
    about = "\n\n".join(
        f"Acme Corp cafe\u0301 point {i}. " + "de\u0301tail " * 90 for i in range(30)
    )
    note = "Call notes. Acme Corp signed.\n\n" + about

    out = compile_note(tmp_path, monkeypatch, note, batch, 12000, pages=page)

    for i in range(15, 30):
        assert unicodedata.normalize("NFC", out.asked).count(f"point {i}. ") == 1, i


@_BOTH
def test_a_cut_off_answer_is_asked_for_again_over_the_same_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    calls = 0

    def cut_once(params: dict[str, Any]) -> str:
        nonlocal calls
        calls += 1
        return _CUT_OFF if calls == 1 else respond(params)

    out = compile_note(tmp_path, monkeypatch, note_with(8000), batch, 12000, answer=cut_once)

    first, second = out.classified
    assert first == second and _THING in second and _THING in out.pages


def test_a_spent_budget_does_not_defer_a_note_that_needs_no_second_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fact = "Quillon Vastrade starts as treasurer in May."

    out = compile_note(
        tmp_path,
        monkeypatch,
        note_with(8000, fact, start="Nothing yet."),
        True,
        12000,
        answer=_claims_about("zq000001", fact),
        pages=_person("Quillon Vastrade"),
        run_args={"max_api_calls": 1},
    )

    assert len(out.classified) == 1 and "Merged." in out.pages


@_BOTH
def test_the_fold_question_carries_the_passage_that_names_the_new_thing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    page = {
        "acme1234-acme-corp.md": "---\nuid: acme1234\ntype: company\nname: Acme Corp\n"
        "access: internal\n---\n\n# Acme Corp\n\nOriginal body line.\n"
    }
    said = "Acme Corp Holdings was founded as the parent."

    def silent(params: dict[str, Any]) -> str:
        content = params["messages"][0]["content"]
        if "New entity name:" in content:
            return '{"decision": "mint", "reason": "another company"}'
        if "## Valid entity types" not in content:
            return respond(params)
        item = {"name": "Acme Corp Holdings", "entity_type": "company", "tags": []}
        return json.dumps([{**item, "access": "internal", "observations": ""}])

    note = note_with(8000, said, start="Acme Corp signed.")
    out = compile_note(tmp_path, monkeypatch, note, batch, 12000, answer=silent, pages=page)

    (asked,) = [
        content
        for r in out.requests
        if "New entity name:" in (content := r["messages"][0]["content"])
    ]
    assert said in asked


def test_a_stand_in_is_bounded_and_falls_back_to_the_start() -> None:
    many = (
        "Start.\n\n"
        + "x " * 1500
        + "\n\n"
        + "\n\n".join(f"Thornhollow point {i}. " + "detail " * 60 for i in range(20))
    )

    said = tiers.note_start(many, "Thornhollow", _config(12000))

    assert "Thornhollow point 0." in said and len(said) <= 2000
    assert tiers.note_start(many, "Unnamed", _config(12000)) == many[:2000]
    assert tiers.note_start(many, "Thornhollow", None) == many[:2000]


def _update(name: str) -> EntityAction:
    return EntityAction(
        kind="update",
        name=name,
        entity_type="",
        tags=[],
        access="",
        existing_uid="u",
        observations="said",
    )


def test_a_passage_asked_about_for_a_page_is_not_asked_about_twice() -> None:
    (question,) = tiers.left_out_escalations(
        [_update("Marrowgate")],
        {"Marrowgate": [(9, "Marrowgate again.")]},
        "s/n.md",
        unread=[(9, "Marrowgate again."), (40, "New.")],
    )

    assert question.description.count("Marrowgate again.") == 1
    assert "New." in question.description
