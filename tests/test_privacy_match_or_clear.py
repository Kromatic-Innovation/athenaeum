# SPDX-License-Identifier: Apache-2.0
"""A librarian run settles each flagged value: match or clear (athenaeum#3999)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import librarian, pii, sensitivity, spend, storage
from athenaeum.models import parse_frontmatter
from athenaeum.request_context import RequestContext
from athenaeum.storage.markers import POINTER_RE
from tests.privacy_support import (
    COMPANY_PAGE,
    GENERAL_EMAIL,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    PRIVATE_EMAIL,
    UNMAPPED,
    VAULT_ADAPTER,
    Model,
    allow,
    compile_store,
    files_holding,
    ledger_rows,
    note,
    opened,
    seed,
    text_of,
    two_notes,
    two_page_model,
)
from tests.privacy_support import page as page_text

TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])


@TRANSPORTS
def test_only_what_a_person_let_stay_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    allow(root, GENERAL_EMAIL)
    two_notes(root)
    model = two_page_model()

    assert compile_store(root, model, monkeypatch, batch=batch) == 0

    person, company = text_of(root, PERSON_PAGE), text_of(root, COMPANY_PAGE)
    assert PRIVATE_EMAIL not in person
    pointer = POINTER_RE.search(person)
    assert pointer is not None and pointer.group(1) == "contact-details"
    assert f"Her personal address is {pointer.group(0)} (home)." in person
    assert f"General enquiries go to {GENERAL_EMAIL} on weekdays." in company

    records = [
        parse_frontmatter(p.read_text(encoding="utf-8"))[0] for p in (root / "vault").glob("*.md")
    ]
    assert [(r["uid"], r["emails"]) for r in records] == [(PERSON_UID, [PRIVATE_EMAIL])]

    (row,) = ledger_rows(root)
    assert (row["page"], row["rule"], row["outcome"], row["by"]) == (
        "*",
        "contact-details",
        "clear",
        "allowlist",
    )


@TRANSPORTS
@pytest.mark.parametrize("config", [MAPPED, UNMAPPED], ids=["mapped", "unmapped"])
def test_a_model_that_clears_everything_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, config: dict[str, Any]
) -> None:
    """It does so in the first run and in every later one."""
    root = seed(tmp_path / "k", config)
    model = two_page_model(**{PRIVATE_EMAIL: "clear"})
    for number in range(2):
        note(root, 2 * number, "Ada Quill gave a personal address today.\n")
        note(root, 2 * number + 1, "Larkspur Press published its enquiries address.\n")
        compile_store(root, model, monkeypatch, batch=batch)
        for value in (PRIVATE_EMAIL, GENERAL_EMAIL):
            assert files_holding(root / "wiki", value) == set()
    assert ledger_rows(root) == [] and len(model.asked) == 2


@TRANSPORTS
def test_second_compile_asks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    allow(root, GENERAL_EMAIL)
    two_notes(root)
    compile_store(root, two_page_model(), monkeypatch, batch=batch)
    before = ledger_rows(root)

    two_notes(root)
    again = two_page_model()
    assert compile_store(root, again, monkeypatch, batch=batch) == 0

    assert again.asked == []
    assert ledger_rows(root) == before
    assert GENERAL_EMAIL in text_of(root, COMPANY_PAGE)
    assert PRIVATE_EMAIL not in text_of(root, PERSON_PAGE)


@TRANSPORTS
def test_a_page_with_no_flagged_value_asks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    note(root, 0, "Ada Quill likes letterpress.\n")
    model = two_page_model()
    model.merge = {"# Ada Quill": "Ada likes letterpress."}
    compile_store(root, model, monkeypatch, batch=batch)
    assert model.asked == []
    assert not (root / "wiki" / "_privacy_clears.jsonl").exists()


def test_a_store_with_no_setting_keeps_the_match_off_public_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", UNMAPPED)
    two_notes(root)
    compile_store(root, two_page_model(), monkeypatch)

    holding = files_holding(root, PRIVATE_EMAIL)
    assert len(holding) == 1
    assert next(iter(holding)).startswith("excluded/sensitivity/contact-details/")
    assert "emails" not in parse_frontmatter(text_of(root, PERSON_PAGE))[0]


@pytest.mark.parametrize("config", [MAPPED, UNMAPPED], ids=["mapped", "unmapped"])
def test_the_pointer_resolves_to_the_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    root = seed(tmp_path / "k", config)
    two_notes(root)
    compile_store(root, two_page_model(), monkeypatch)
    with opened(root) as store:
        shown = store.vault.resolve(text_of(root, PERSON_PAGE))
    assert PRIVATE_EMAIL in shown


def test_a_failed_filing_writes_no_page_and_keeps_the_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    two_notes(root)
    before = text_of(root, PERSON_PAGE)

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the private location took no write")

    with monkeypatch.context() as broken:
        broken.setattr(pii, "record_contact_value", refuse)
        compile_store(root, two_page_model(), monkeypatch)
    assert text_of(root, PERSON_PAGE) == before
    assert len(list((root / "raw" / "sessions").glob("*.md"))) == 1

    # The failed note waits its turn; another one about her files the value.
    note(root, 2, "Ada Quill gave her address once more.\n")
    compile_store(root, two_page_model(), monkeypatch)
    assert POINTER_RE.search(text_of(root, PERSON_PAGE))


@TRANSPORTS
def test_the_run_budget_stops_the_question_and_the_value_leaves_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    two_notes(root)
    monkeypatch.setattr(spend, "ceiling_tripped", lambda *a, **kw: None)
    monkeypatch.setattr(librarian, "_may_ask_privacy", lambda ctx: False)
    model = two_page_model()
    compile_store(root, model, monkeypatch, batch=batch)
    assert model.asked == []
    assert GENERAL_EMAIL not in text_of(root, COMPANY_PAGE)
    assert PRIVATE_EMAIL not in text_of(root, PERSON_PAGE)


def test_the_limits_of_the_run_cover_the_question(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = SimpleNamespace(
        max_api_calls=10,
        usage=SimpleNamespace(api_calls=9),
        deadline_exceeded=lambda: False,
        provider="api",
        config=None,
    )
    monkeypatch.setattr(librarian, "run_wiki", lambda ctx: SimpleNamespace(store=None))
    monkeypatch.setattr(spend, "ceiling_tripped", lambda *a, **kw: None)
    assert librarian._may_ask_privacy(ctx)
    ctx.usage.api_calls = 10
    assert not librarian._may_ask_privacy(ctx)
    ctx.usage.api_calls = 0
    ctx.deadline_exceeded = lambda: True
    assert not librarian._may_ask_privacy(ctx)
    ctx.deadline_exceeded = lambda: False
    monkeypatch.setattr(spend, "ceiling_tripped", lambda *a, **kw: "per-run limit")
    assert not librarian._may_ask_privacy(ctx)


def test_who_may_read_the_value_behind_a_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", UNMAPPED)
    two_notes(root)
    compile_store(root, two_page_model(), monkeypatch)
    text = text_of(root, PERSON_PAGE)
    with opened(root) as store:
        for name in ("librarian", "scheduled"):
            with storage.acting_as(RequestContext.system(name)):
                assert store.vault.resolve(text) == text
        removed = {
            **UNMAPPED,
            "privacy": {
                "rules": [
                    {
                        "name": "contact-details",
                        "description": "Any.",
                        "detectors": ["email"],
                        "to": {"field": "contact_details", "in": "vault"},
                    }
                ]
            },
            "storage": MAPPED["storage"],
        }
    # The rule now keeps its values elsewhere; a card made before is still found.
    with opened(root, removed) as store:
        assert PRIVATE_EMAIL in store.vault.resolve(text)


@TRANSPORTS
def test_an_undecided_value_that_starts_with_a_cleared_one_leaves_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    allow(root, GENERAL_EMAIL)
    two_notes(root)
    model = two_page_model()
    longer = f"{GENERAL_EMAIL}.example"
    model.merge["# Larkspur Press"] = f"Write to {GENERAL_EMAIL} or to {longer} instead."
    compile_store(root, model, monkeypatch, batch=batch)
    company = text_of(root, COMPANY_PAGE)
    assert f"Write to {GENERAL_EMAIL} or to  instead." in POINTER_RE.sub("", company)


@TRANSPORTS
@pytest.mark.parametrize("decision", ["match", "unsure"])
def test_a_value_written_around_a_pointer_leaves_the_page_and_the_pointer_still_leads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, decision: str
) -> None:
    class Salary:
        name = "salary-line"

        def detect(self, *, text: str, frontmatter: Any) -> list[Any]:
            return [
                sensitivity.SensitivityMatch(recognizer=self.name, value=m.group(0), span=m.span())
                for m in re.finditer(r"Salary: [^\n]*", text)
            ]

    known = dict(sensitivity._REGISTERED_RECOGNIZERS)
    monkeypatch.setattr(sensitivity, "_REGISTERED_RECOGNIZERS", known)
    sensitivity.register_recognizer(Salary())
    rule = {
        "name": "pay",
        "description": "What somebody earns.",
        "detectors": ["salary-line"],
        "to": {"field": "pay_notes", "in": "vault"},
    }
    root = seed(tmp_path / "k", {**MAPPED, "privacy": {"rules": [rule]}})
    note(root, 0, "Ada Quill gave a personal address today.\n")
    compile_store(root, two_page_model(), monkeypatch, batch=batch)
    before = text_of(root, PERSON_PAGE)
    pointer = POINTER_RE.search(before)
    assert pointer is not None

    line = f"Salary: 90k, ask {pointer.group(0)} first."
    note(root, 1, "Ada Quill talked about her pay.\n")
    model = two_page_model(**{line: decision})
    model.merge["# Ada Quill"] = line
    compile_store(root, model, monkeypatch, batch=batch)

    after = text_of(root, PERSON_PAGE)
    assert "90k" not in after and before.splitlines()[-1] in after
    assert after.count("[sensitive:pay:") == 1 and after.count(pointer.group(0)) == 1
    with opened(root) as store:
        shown = store.vault.resolve(after).replace("\u2063", "")
    assert f"Salary: 90k, ask {PRIVATE_EMAIL} first." in shown


# -- where a value goes, and what is not kept at all -----------------------------------------

PHONE = "555-010-0177"
PROTESTS = "the 1989 Tiananmen Square protests"


def _routes(*routes: tuple[str, str, list[str]], **more: Any) -> dict[str, Any]:
    """A store with the location ``vault`` and only these ``(page type, field, to)`` routes."""
    listed = [{"page_type": t, "fields": [f], "to": to} for t, f, to in routes]
    return {
        "storage": {"history": "none", "adapters": VAULT_ADAPTER, "routes": listed},
        **more,
    }


def _detector(monkeypatch: pytest.MonkeyPatch, name: str, pattern: str) -> dict[str, Any]:
    """A detector called *name* and the rule of that name, whose field is ``<name>_notes``."""

    def detect(*, text: str, frontmatter: Any) -> list[Any]:
        return [
            sensitivity.SensitivityMatch(recognizer=name, value=m.group(0), span=m.span())
            for m in re.finditer(pattern, text)
        ]

    known = dict(sensitivity._REGISTERED_RECOGNIZERS)
    monkeypatch.setattr(sensitivity, "_REGISTERED_RECOGNIZERS", known)
    sensitivity.register_recognizer(SimpleNamespace(name=name, detect=detect))
    return {
        "name": name,
        "description": f"What {name} is.",
        "detectors": [name],
        "to": {"field": f"{name}_notes"},
    }


def _about(root: Path, text: str, **verdicts: str) -> Model:
    """A note about Ada, and a model that adds *text* to her page."""
    note(root, 0, "Ada Quill was in touch today.\n")
    return Model(verdicts, merge={"# Ada Quill": text})


@TRANSPORTS
def test_a_value_is_kept_although_another_field_of_its_rule_is_stored_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    routes = _routes(("*", "emails", []), ("*", "phones", ["vault"]))
    root = seed(tmp_path / "k", routes)
    street = "123 Maple Street, Springfield, IL 62704"
    text = f"Ring {PHONE} or come to {street}."
    model = _about(root, text, **{PHONE: "match", street: "match"})
    assert compile_store(root, model, monkeypatch, batch=batch) == 0

    page = text_of(root, PERSON_PAGE)
    assert PHONE not in page and "Maple" not in page and "not stored" not in page
    assert {f.split("/")[0] for f in files_holding(root, PHONE)} == {"vault"}
    assert {f.split("/")[0] for f in files_holding(root, street)} == {"excluded"}
    with opened(root) as store:
        assert text in store.vault.resolve(page).replace("\u2063", "")


@TRANSPORTS
def test_undecided_text_stops_no_page_although_a_field_of_its_rule_is_stored_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", _routes(("*", "emails", [])))
    model = _about(root, f"She wrote about {PROTESTS}.")
    assert compile_store(root, model, monkeypatch, batch=batch) == 0

    page = text_of(root, PERSON_PAGE)
    assert "She wrote about the [sensitive:contact-details:" in page
    with opened(root) as store:
        assert PROTESTS in store.vault.resolve(page).replace("\u2063", "")
    assert len(model.asked) == 1
    compile_store(root, model, monkeypatch, batch=batch)  # the note is done with
    assert len(model.asked) == 1


@TRANSPORTS
@pytest.mark.parametrize("case", ["written-rule", "page-type", "untyped-page", "one-of-two-rules"])
def test_a_discarded_value_is_not_asked_about_and_not_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, case: str
) -> None:
    value, other, pages = "gripe", "Maple", None
    rules = [_detector(monkeypatch, "illness", r"\bgripe\b")]
    routes = [("*", "illness_notes", [])]
    if case == "page-type":
        rules[0]["to"] = {"page_type": "illness"}
        routes = []
    elif case == "untyped-page":
        value, rules, routes = PHONE, [], [("*", "phones", [])]
        untyped = page_text(PERSON_UID, "person", "Ada Quill").replace("type: person\n", "")
        pages = {PERSON_PAGE: untyped}
    elif case == "one-of-two-rules":
        rules.append({**_detector(monkeypatch, "health", r"\bgripe\b")})
        routes.append(("*", "health_notes", ["vault"]))
    config = _routes(*routes, **({"privacy": {"rules": rules}} if rules else {}))
    if case == "page-type":
        config["storage"]["routes"] = [{"page_type": "illness", "to": []}]
    root = seed(tmp_path / "k", config, pages=pages)
    text = f"She said {value} at 123 {other} Street."
    model = _about(root, text, **{value: "match"})
    assert compile_store(root, model, monkeypatch, batch=batch) == 0

    page = text_of(root, PERSON_PAGE)
    assert "She said  at [sensitive:contact-details:" in page
    assert files_holding(root, value) <= {"athenaeum.yaml"}
    assert len(model.requests) == 1  # about the street
    assert value not in model.requests[0]["messages"][0]["content"].split("<page>")[1]
    assert sum(storage.discard_counts().values()) == 1


@TRANSPORTS
def test_a_question_for_a_person_goes_through_the_same_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    model = _about(root, "", **{PRIVATE_EMAIL: "match"})
    model.reply = f"ESCALATE: is {PRIVATE_EMAIL} still hers?\n---\nWrite to {PRIVATE_EMAIL}."
    compile_store(root, model, monkeypatch, batch=batch)

    question = text_of(root, "_pending_questions.md")
    assert "is [sensitive:contact-details:" in question and "still hers?" in question
    assert "Write to [sensitive:contact-details:" in question
    assert not {f for f in files_holding(root, PRIVATE_EMAIL) if not f.startswith("vault/")}
    assert len(model.asked) == 1  # what was decided about the question holds for the text
