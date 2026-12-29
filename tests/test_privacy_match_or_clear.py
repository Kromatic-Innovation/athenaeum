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
    COMPANY_UID,
    GENERAL_EMAIL,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    PRIVATE_EMAIL,
    UNMAPPED,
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

TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])


@TRANSPORTS
def test_match_moves_the_value_and_clear_leaves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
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
        COMPANY_UID,
        "contact-details",
        "clear",
        "librarian",
    )


@TRANSPORTS
def test_second_compile_asks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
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
    two_notes(root)
    model = two_page_model()
    longer = f"{GENERAL_EMAIL}.example"
    model.merge["# Larkspur Press"] = f"Write to {GENERAL_EMAIL} or to {longer} instead."
    compile_store(root, model, monkeypatch, batch=batch)
    company = text_of(root, COMPANY_PAGE)
    assert f"Write to {GENERAL_EMAIL} or to  instead." in company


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
