# SPDX-License-Identifier: Apache-2.0
"""A privacy rule covers raw notes, fields of pages that are there, and the lists of questions
and merges, as the class route it replaces does (athenaeum#4561).

Every person, organisation, address and number here is invented.
"""

from __future__ import annotations

import ast
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

import athenaeum
from athenaeum import storage
from athenaeum.merge_drop_guard import digest_sentence, draft_was_edited, item_drops
from athenaeum.merge_privacy import merge_texts
from athenaeum.merge_resolution import resolve_merge
from athenaeum.models import parse_frontmatter
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from athenaeum.pii_attribution import build_attribution_context, recorded_value_key
from athenaeum.privacy_decide import deciding
from athenaeum.privacy_rules import active_rules, deprecation_notices, own_rules
from athenaeum.privacy_settle import settle_fields
from athenaeum.queue_scrub import withhold_in_lists
from athenaeum.storage.clears import BY_OPERATOR, OUTCOME_CLEAR, Clear, append_clears, rule_revision
from athenaeum.storage.loading import load_config
from athenaeum.storage.markers import POINTER_RE
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    PRIVATE_EMAIL,
    UNMAPPED,
    Model,
    allow,
    compile_store,
    note,
    opened,
    page,
    seed,
    text_of,
    two_page_model,
)

PHONE = "+1 415 555 0134"
SECOND = "+1 415 555 0199"
QUESTIONS = "_pending_questions.md"
MERGES = "_pending_merges.md"

#: The store as it is with a class route ...
CLASS_ROUTE: dict[str, Any] = {
    "sensitivity": {"routing": {"enabled": True}},
    "storage": {
        **MAPPED["storage"],
        "history": "git",
        "routes": [*MAPPED["storage"]["routes"], {"sensitivity_class": "pii", "to": ["vault"]}],
    },
}


def _printed_rule() -> dict[str, Any]:
    """The settings the deprecation message about the class route prints."""
    (message,) = deprecation_notices(
        CLASS_ROUTE,
        lambda name: storage.compile_placement(CLASS_ROUTE).placement_for(value_class=name),
        lambda name: True,
    )
    found = re.search(r": \n(privacy:.*?)\nA rule covers", message, re.S)
    assert found is not None, message
    printed = yaml.safe_load(found[1])
    assert isinstance(printed, dict)
    return printed


#: ... and with the rule printed for it in its place, as the guide says to switch.
RULE: dict[str, Any] = {
    "sensitivity": {"routing": {"enabled": True, "classes": {"pii": {"action": "off"}}}},
    "storage": {**MAPPED["storage"], "history": "git"},
    "privacy": _printed_rule()["privacy"],
}
#: No rules of its own and no class route.
PLAIN: dict[str, Any] = {"storage": {**MAPPED["storage"], "history": "git"}}
BOTH = pytest.mark.parametrize("config", [CLASS_ROUTE, RULE], ids=["class route", "rule"])


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout


def _store(tmp_path: Path, config: dict[str, Any], **given: Any) -> Path:
    root = seed(tmp_path / "k", config, **given)
    (root / ".gitignore").write_text("vault/\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    return root


def _commit_everything(store: Any) -> None:
    """A whole-directory commit, as a snapshot makes."""
    repo = storage.repository(store.directory())
    assert repo is not None
    repo.snapshot("everything")


def _history(root: Path) -> str:
    return _git(root, "log", "--all", "-p", "--format=%H")


def _clear(root: Path, store: Any, value: str, uid: str) -> None:
    config = load_config(root)
    build_attribution_context(store, config)  # makes the key
    key = recorded_value_key(store, config)
    assert key is not None
    (rule,) = [r for r in active_rules(config) if r.name == "contact-details"]
    row = Clear(
        uid, rule.name, rule_revision(rule), key.of(value), outcome=OUTCOME_CLEAR, by=BY_OPERATOR
    )
    append_clears(store, [row])


# --- raw notes ---------------------------------------------------------------


@BOTH
def test_a_value_in_a_raw_note_is_in_no_commit_of_a_run(
    tmp_path: Path, config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path, config)
    note(root, 0, f"Ada Quill can be reached at {PRIVATE_EMAIL} today.\n")
    note(root, 1, "Larkspur Press moved.\n")
    assert compile_store(root, Model({PRIVATE_EMAIL: "match"}), monkeypatch) == 0
    assert _git(root, "rev-list", "--count", "HEAD").strip() != "1"
    assert PRIVATE_EMAIL not in _history(root)


@BOTH
def test_nor_when_the_run_stops_halfway(
    tmp_path: Path, config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path, config)
    note(root, 0, "Larkspur Press moved.\n")
    note(root, 1, f"Ada Quill can be reached at {PRIVATE_EMAIL} today.\n")
    compile_store(root, two_page_model(), monkeypatch, max_files=1)
    with opened(root) as store:
        _commit_everything(store)
    left = [p for p in (root / "raw").rglob("*.md")]
    assert left, "the run took both notes, so it did not stop halfway"
    assert PRIVATE_EMAIL not in _history(root)


def test_the_note_that_stays_out_is_left_as_it_was(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path, {**RULE, "librarian": {"hold_unscreened_raw": False}})
    note(root, 0, f"Ada Quill can be reached at {PRIVATE_EMAIL} today.\n")
    note(root, 1, "Larkspur Press moved.\n")
    (root / "raw" / "sessions" / "20240412T120000Z-aabbccdd.md").write_bytes(b"caf\xe9 \xff\n")
    with caplog.at_level(logging.INFO):
        compile_store(root, two_page_model(), monkeypatch, max_files=0)
    tracked = _git(root, "ls-files", "raw").splitlines()
    assert tracked == ["raw/sessions/20240411T120000Z-aabbccd1.md"]
    assert "1 note(s) in raw/ have a value a privacy rule flags" in caplog.text
    assert "1 note(s) in raw/ cannot be screened" in caplog.text
    assert "20240412T120000Z-aabbccdd.md" in caplog.text
    assert PRIVATE_EMAIL not in caplog.text


def test_a_note_a_detector_failed_on_is_not_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.privacy_rules import Hit
    from athenaeum.storage import raw_hold

    monkeypatch.setattr(
        raw_hold, "detect", lambda rules, text: [Hit("contact-details", "email", None)]
    )
    root = _store(tmp_path, RULE)
    note(root, 1, "Larkspur Press moved.\n")
    with opened(root) as store:
        _commit_everything(store)
    assert _git(root, "ls-files", "raw") == ""


def test_without_rules_of_its_own_a_store_commits_its_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path, {"storage": {"history": "git"}})
    note(root, 0, f"Ada Quill can be reached at {PRIVATE_EMAIL} today.\n")
    with opened(root) as store:
        _commit_everything(store)
    compile_store(root, two_page_model(), monkeypatch)
    assert PRIVATE_EMAIL in _history(root)


# --- fields of pages that are there ------------------------------------------


def _with_field(name: str, value: Any) -> str:
    text = page(PERSON_UID, "person", "Ada Quill")
    return text.replace("name: Ada Quill\n", "name: Ada Quill\n" + yaml.safe_dump({name: value}))


def _field_model(**verdicts: str) -> Model:
    return Model(verdicts)


@pytest.mark.parametrize(("verdict", "questions_asked"), [("match", 0), ("unsure", 1)])
def test_a_value_in_a_field_of_a_page_leaves_it(
    tmp_path: Path, verdict: str, questions_asked: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = _with_field("office_note", ["day shift", f"call {PHONE}"])
    root = _store(tmp_path, RULE, pages={PERSON_PAGE: text})
    model = _field_model(**{f"call {PHONE}": verdict})
    compile_store(root, model, monkeypatch)
    meta, body = parse_frontmatter(text_of(root, PERSON_PAGE))
    assert meta["office_note"][0] == "day shift"
    assert POINTER_RE.fullmatch(meta["office_note"][1])
    assert body == parse_frontmatter(text)[1]
    questions = root / "wiki" / QUESTIONS
    asked = questions.read_text("utf-8").count("- [ ]") if questions.exists() else 0
    assert asked == questions_asked
    before, calls = text_of(root, PERSON_PAGE), len(model.asked)
    compile_store(root, model, monkeypatch)
    assert text_of(root, PERSON_PAGE) == before
    assert (questions.read_text("utf-8").count("- [ ]") if asked else 0) == asked
    assert len(model.asked) == calls


def test_what_may_stay_in_a_field_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = page(PERSON_UID, "person", "Ada Quill").replace(
        "name: Ada Quill\n",
        "name: Ada Quill\n"
        "hubspot_id: '4155550134'\n"
        "source_ref: 'call +1 415 555 0199'\n"
        f"office_note: 'call {PHONE}'\n",
    )
    root = _store(tmp_path, RULE, pages={PERSON_PAGE: text})
    with opened(root) as store:
        _clear(root, store, f"call {PHONE}", PERSON_UID)
    compile_store(root, Model({}), monkeypatch)
    assert text_of(root, PERSON_PAGE) == text


def test_without_rules_of_its_own_a_store_keeps_the_fields_of_its_pages(tmp_path: Path) -> None:
    text = _with_field("office_note", f"call {PHONE}")
    root = _store(tmp_path, PLAIN, pages={PERSON_PAGE: text})
    with opened(root) as store, deciding(None, load_config(root), None):
        assert settle_fields(store, load_config(root)) == 0
    assert text_of(root, PERSON_PAGE) == text


def test_the_rule_leaves_no_value_in_a_field_that_the_class_route_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One store twice: a page with a flagged field, and a note that brings another."""
    left: dict[str, set[str]] = {}
    for name, config in (("class route", CLASS_ROUTE), ("rule", RULE)):
        pages = {PERSON_PAGE: _with_field("office_note", f"call {PHONE}")}
        root = _store(tmp_path / name.replace(" ", "-"), config, pages=pages)
        brought = page(COMPANY_UID, "person", "Bo Lark", f"Write to {PRIVATE_EMAIL}.")
        brought = brought.replace("name: Bo Lark\n", f"name: Bo Lark\ndesk_note: {SECOND}\n")
        (root / "raw" / "sessions" / "20240411T120000Z-aabbccd1.md").write_text(brought, "utf-8")
        compile_store(root, Model({}), monkeypatch)
        text = "".join(p.read_text("utf-8") for p in (root / "wiki").glob("aaaa*.md"))
        assert "Ada Quill" in text and "Bo Lark" in text
        left[name] = {v for v in (PHONE, SECOND, PRIVATE_EMAIL) if v in text}
    assert left["rule"] == set()
    assert left["rule"] <= left["class route"]


# --- the lists of questions and merges ---------------------------------------


def _propose(root: Path, store: Any, draft: str, rationale: str, **given: Any) -> str:
    wiki = root / "wiki"
    return write_pending_merge(
        wiki / MERGES,
        merge_target_name=PERSON_PAGE.removesuffix(".md"),
        sources=[str(wiki / PERSON_PAGE), str(wiki / COMPANY_PAGE)],
        rationale=rationale,
        draft_merged_body=draft,
        confidence=0.9,
        store=store,
        **given,
    )


DRAFT = page(PERSON_UID, "person", "Ada Quill", f"Write to {PRIVATE_EMAIL}.").replace(
    "name: Ada Quill\n", f"name: Ada Quill\noffice_note: call {PHONE}\n"
)


@BOTH
def test_a_new_merge_proposal_holds_no_value(tmp_path: Path, config: dict[str, Any]) -> None:
    root = _store(tmp_path, config)
    with opened(root) as store:
        _propose(root, store, DRAFT, f"Both say {PRIVATE_EMAIL}.", withhold=merge_texts)
    text = text_of(root, MERGES)
    assert PRIVATE_EMAIL not in text and PHONE not in text
    (proposal,) = parse_pending_merges(root / "wiki" / MERGES)
    assert POINTER_RE.search(proposal.rationale)
    assert POINTER_RE.search(proposal.draft_merged_body)


QUESTION = f"""# Pending Questions

## [2026-12-01] Entity: "Ada Quill" (from sessions/20240411T120000Z-aabbccd1.md)
- [ ] Is {PRIVATE_EMAIL} still in use?

**Conflict type**: factual
**Description**: Another note gives {PHONE}.
"""


@BOTH
def test_the_lists_hold_no_value_after_a_run(
    tmp_path: Path, config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A question raised while the store runs, and a proposal, in the same store twice."""
    root = _store(tmp_path, config)
    with opened(root) as store:
        from athenaeum.queue_privacy import raise_question

        raise_question(
            store,
            load_config(root),
            root / "wiki" / QUESTIONS,
            f"Is {PRIVATE_EMAIL} still in use?",
            f"Another note gives {PHONE}.",
        )
        _propose(root, store, DRAFT, f"Both say {PRIVATE_EMAIL}.", withhold=merge_texts)
    note(root, 0, "Larkspur Press moved.\n")
    compile_store(root, two_page_model(), monkeypatch)
    for name in (QUESTIONS, MERGES):
        assert PRIVATE_EMAIL not in text_of(root, name) and PHONE not in text_of(root, name)
    assert PRIVATE_EMAIL not in _history(root) and PHONE not in _history(root)


def test_a_run_withholds_what_the_lists_hold_before_it_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.answers import parse_pending_questions

    root = _store(tmp_path, RULE)
    wiki = root / "wiki"
    (wiki / QUESTIONS).write_text(QUESTION, encoding="utf-8")
    with opened(root) as store:
        _propose(root, store, DRAFT, f"Both say {PRIVATE_EMAIL}." + digest_sentence(DRAFT))
    assert PHONE in text_of(root, MERGES)
    (wiki / "_pending_merges_archive.md").write_text(text_of(root, MERGES), encoding="utf-8")
    asked, merge = parse_pending_questions(wiki / QUESTIONS), parse_pending_merges(wiki / MERGES)
    compile_store(root, two_page_model(), monkeypatch)
    for name in (QUESTIONS, MERGES, "_pending_merges_archive.md"):
        assert PRIVATE_EMAIL not in text_of(root, name) and PHONE not in text_of(root, name)
    assert PRIVATE_EMAIL not in _history(root) and PHONE not in _history(root)
    (after,) = parse_pending_questions(wiki / QUESTIONS)
    assert (after.id, after.answered) == (asked[0].id, False)
    (now,) = parse_pending_merges(wiki / MERGES)
    assert (now.id, now.sources, now.resolved) == (merge[0].id, merge[0].sources, False)
    assert not draft_was_edited(now)
    settled = text_of(root, MERGES)
    compile_store(root, two_page_model(), monkeypatch)
    assert text_of(root, MERGES) == settled


def test_lists_whose_values_cannot_be_withheld_stay_out_of_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum import queue_privacy

    def away(*args: Any, **kwargs: Any) -> Any:
        raise OSError("the disk is away")

    root = _store(tmp_path, RULE)
    (root / "wiki" / QUESTIONS).write_text(QUESTION, encoding="utf-8")
    with opened(root) as store:
        _propose(root, store, DRAFT, f"Both say {PRIVATE_EMAIL}.")
    note(root, 0, "Larkspur Press moved.\n")
    with monkeypatch.context() as patch:
        patch.setattr(queue_privacy, "settle_text", away)
        compile_store(root, two_page_model(), patch)
    assert "could not be withheld" in caplog.text
    assert PRIVATE_EMAIL in text_of(root, QUESTIONS)
    assert _git(root, "rev-list", "--count", "HEAD").strip() != "1"
    assert PRIVATE_EMAIL not in _history(root) and PHONE not in _history(root)
    compile_store(root, two_page_model(), monkeypatch)
    assert QUESTIONS in _git(root, "ls-files", "wiki") and MERGES in _git(root, "ls-files", "wiki")
    assert PRIVATE_EMAIL not in _history(root) and PHONE not in _history(root)


@pytest.mark.parametrize("unread", [False, True], ids=["other lines", "not readable"])
def test_every_line_of_a_proposal_goes_through_the_rules(tmp_path: Path, unread: bool) -> None:
    root = _store(tmp_path, RULE)
    with opened(root) as store:
        _propose(root, store, "The draft.\n", "The same person.")
        path = root / "wiki" / MERGES
        text = path.read_text(encoding="utf-8").rstrip("\n") + "\n"
        text += f"**Decision**: ask {PRIVATE_EMAIL}\n**Retired**: 2026-12-01T10:00:00Z ({PHONE})\n"
        path.write_text(text.replace("- [ ]", "-", 1) if unread else text, encoding="utf-8")
        assert withhold_in_lists(store, load_config(root)) == {MERGES: 1}
    now = text_of(root, MERGES)
    assert PRIVATE_EMAIL not in now and PHONE not in now
    assert "**Retired**: 2026-12-01T10:00:00Z (" in now


def test_a_rule_in_a_file_of_its_own_counts(tmp_path: Path) -> None:
    config = {key: value for key, value in RULE.items() if key != "privacy"}
    root = _store(tmp_path, config)
    assert not own_rules(load_config(root))
    (rule,) = RULE["privacy"]["rules"]
    (root / "privacy-rules").mkdir()
    (root / "privacy-rules" / "contact-details.yaml").write_text(yaml.safe_dump(rule), "utf-8")
    assert own_rules(load_config(root))
    note(root, 0, f"Ada Quill can be reached at {PRIVATE_EMAIL} today.\n")
    with opened(root) as store:
        _commit_everything(store)
    assert _git(root, "ls-files", "raw") == "" and PRIVATE_EMAIL not in _history(root)


def test_a_question_can_still_be_answered(tmp_path: Path) -> None:
    from athenaeum.answers import parse_pending_questions, resolve_by_id

    root = _store(tmp_path, RULE)
    path = root / "wiki" / QUESTIONS
    path.write_text(QUESTION, encoding="utf-8")
    (asked,) = parse_pending_questions(path)
    with opened(root) as store:
        assert withhold_in_lists(store, load_config(root))
        result = resolve_by_id(path, asked.id, "It is not.", agent="librarian")
    assert result["ok"], result
    assert PRIVATE_EMAIL not in text_of(root, QUESTIONS)


def test_a_merge_can_still_be_approved(tmp_path: Path) -> None:
    """The draft and the page say the same about a field, so nothing counts as dropped."""
    pages = {
        PERSON_PAGE: DRAFT,
        COMPANY_PAGE: page(COMPANY_UID, "person", "Ada Quill", "Also Ada."),
    }
    root = _store(tmp_path, RULE, pages=pages)
    config = load_config(root)
    with opened(root) as store:
        _propose(root, store, DRAFT, "The same person.")
        assert withhold_in_lists(store, config) == {MERGES: 1}
        with deciding(None, config, None):
            assert settle_fields(store, config) == 1
        (proposal,) = parse_pending_merges(root / "wiki" / MERGES)
        assert item_drops(proposal) == []
        done = resolve_merge(root / "wiki" / MERGES, proposal.id, "approve", store=store)
    assert done["ok"], done
    assert PHONE not in text_of(root, PERSON_PAGE)


def test_a_value_cleared_for_a_page_of_the_merge_stays(tmp_path: Path) -> None:
    root = _store(tmp_path, RULE)
    with opened(root) as store:
        _clear(root, store, PRIVATE_EMAIL, COMPANY_UID)
        _propose(root, store, DRAFT, f"Both say {PRIVATE_EMAIL}.", withhold=merge_texts)
    text = text_of(root, MERGES)
    assert text.count(PRIVATE_EMAIL) == 2
    assert PHONE not in text


def test_an_allowlisted_value_stays_in_a_proposal(tmp_path: Path) -> None:
    root = _store(tmp_path, RULE)
    allow(root, PRIVATE_EMAIL)
    with opened(root) as store:
        _propose(root, store, DRAFT, f"Both say {PRIVATE_EMAIL}.", withhold=merge_texts)
    assert text_of(root, MERGES).count(PRIVATE_EMAIL) == 2


def test_a_proposal_whose_value_cannot_be_put_away_is_not_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum import queue_privacy

    def away(*args: Any, **kwargs: Any) -> Any:
        raise OSError("the disk is away")

    root = _store(tmp_path, RULE)
    monkeypatch.setattr(queue_privacy, "settle_text", away)
    with opened(root) as store:
        assert _propose(root, store, DRAFT, "The same person.", withhold=merge_texts) == ""
    assert not (root / "wiki" / MERGES).exists()
    assert "not queued" in caplog.text and PRIVATE_EMAIL not in caplog.text


@pytest.mark.parametrize("config", [PLAIN, UNMAPPED], ids=["mapped", "unmapped"])
def test_without_rules_of_its_own_the_lists_stay_as_they_were(
    tmp_path: Path, config: dict[str, Any]
) -> None:
    root = seed(tmp_path / "k", config)
    (root / "wiki" / QUESTIONS).write_text(QUESTION, encoding="utf-8")
    with opened(root) as store:
        with_step = _propose(root, store, DRAFT, "Same.", withhold=merge_texts)
        assert withhold_in_lists(store, load_config(root)) == {}
    assert PRIVATE_EMAIL in with_step and with_step in text_of(root, MERGES)
    assert text_of(root, QUESTIONS) == QUESTION


def test_every_writer_of_a_proposal_goes_through_the_step() -> None:
    source = Path(athenaeum.__file__).parent
    without = []
    calls = 0
    for path in source.rglob("*.py"):
        text = path.read_text("utf-8")
        if "write_pending_merge(" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "write_pending_merge":
                calls += 1
                given = {k.arg: ast.unparse(k.value) for k in node.keywords}
                if given.get("withhold") != "merge_texts":
                    without.append(f"{path.name}:{node.lineno}")
    assert calls >= 7
    assert not without
