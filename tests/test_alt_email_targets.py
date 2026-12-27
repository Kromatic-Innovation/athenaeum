# SPDX-License-Identifier: Apache-2.0
"""An ``alt_emails`` target is looked up as an ``email`` one, and creates nothing."""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from athenaeum import pii
from athenaeum.corrections import process_correction_record
from athenaeum.corrections_registry import load_target_registry
from athenaeum.storage import facade_for
from tests.store_support import wiki_index
from tests.test_ingest_answers_pass_4184 import CONFIG, _block, _pending, _run, _seed

#: Contact records kept off the wiki, as an install with contact data routes them.
CFG: dict[str, Any] = {**CONFIG, "storage": {"mapping": {"pii": "excluded"}}}
ADDRESS = "jane@x.test"
UNKNOWN = "nobody@x.test"


def _contact(root: Path, uid: str, address: str, name: str = "c1.md") -> None:
    folder = pii.contacts_surface_root(facade_for(root), CFG)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(
        f"---\nuid: {uid}\npii: true\nalt_emails:\n  - {address}\n---\n", encoding="utf-8"
    )


def _target(key: str, address: str) -> dict[str, Any]:
    return {"handle": {key: address}, "type": "person"}


def _wiki_text(wiki: Path) -> dict[str, str]:
    """Every file under wiki/ that is not one of the queues or the engine's own."""
    return {
        p.name: p.read_text(encoding="utf-8")
        for p in wiki.glob("*.md")
        if not p.name.startswith("_")
    }


def _send(root: Path, content_reader: Any, target: dict[str, Any]) -> Any:
    store = facade_for(root)
    record = {
        "record": "correction",
        "target": target,
        "op": "set",
        "field": "current_title",
        "value": "VP",
        "source": "api:vendor",
        "observed_at": date.today().isoformat(),
    }
    return process_correction_record(
        record,
        {"schema_version": 1, "submitter": "svc", "defaults": {}},
        index=wiki_index(root / "wiki", reader=content_reader),
        store=store,
        registry_entities=load_target_registry(store),
        config=CFG,
    )


def test_an_address_on_a_contact_record_finds_the_person(
    tmp_path: Path, content_reader: Any
) -> None:
    wiki = _seed(tmp_path, pages=2)
    _contact(tmp_path, "p1", ADDRESS)

    result = _send(tmp_path, content_reader, _target("alt_emails", ADDRESS))

    assert result.disposition == "applied"
    assert "current_title: VP" in (wiki / "p1-person-1.md").read_text(encoding="utf-8")
    assert len(_wiki_text(wiki)) == 2
    assert not any(ADDRESS in text for text in _wiki_text(wiki).values())


def test_a_ratified_correction_by_that_address_is_applied(tmp_path: Path) -> None:
    wiki = _seed(tmp_path, pages=2)
    _contact(tmp_path, "p1", ADDRESS)
    _pending(wiki, [_block(1, _target("alt_emails", ADDRESS))])

    report = _run(tmp_path, CFG)

    assert (report.corrections_applied, report.held) == (1, 0)
    assert len(_wiki_text(wiki)) == 2
    assert not any(ADDRESS in text for text in _wiki_text(wiki).values())


@pytest.mark.parametrize("key", ["email", "alt_emails"])
def test_an_unknown_address_creates_nothing(
    tmp_path: Path, content_reader: Any, key: str
) -> None:
    wiki = _seed(tmp_path, pages=2)
    before = _wiki_text(wiki)

    result = _send(tmp_path, content_reader, _target(key, UNKNOWN))

    assert (result.disposition, result.reason) == ("parked", "email-handle-no-match")
    assert _wiki_text(wiki) == before


def test_a_ratified_unknown_address_is_held_and_creates_nothing(tmp_path: Path) -> None:
    wiki = _seed(tmp_path, pages=2)
    before = _wiki_text(wiki)
    _pending(wiki, [_block(1, _target("alt_emails", UNKNOWN))])

    report = _run(tmp_path, CFG)

    assert report.held == 1
    assert _wiki_text(wiki) == before


def test_an_address_a_page_still_lists_finds_that_page(
    tmp_path: Path, content_reader: Any
) -> None:
    wiki = _seed(tmp_path, pages=2)
    page = wiki / "p1-person-1.md"
    page.write_text(
        page.read_text(encoding="utf-8").replace(
            "type: person\n", f"type: person\nalt_emails: [{ADDRESS}]\n"
        ),
        encoding="utf-8",
    )

    result = _send(tmp_path, content_reader, _target("alt_emails", ADDRESS))

    assert result.disposition == "applied"
    assert len(_wiki_text(wiki)) == 2


def test_two_people_for_one_address_stay_a_question(
    tmp_path: Path, content_reader: Any
) -> None:
    wiki = _seed(tmp_path, pages=2)
    _contact(tmp_path, "p0", ADDRESS, "c0.md")
    _contact(tmp_path, "p1", ADDRESS, "c1.md")
    before = _wiki_text(wiki)

    result = _send(tmp_path, content_reader, _target("alt_emails", ADDRESS))

    assert (result.disposition, result.reason) == (
        "raised-tier",
        "target unresolvable: email-handle-ambiguous",
    )
    assert _wiki_text(wiki) == before


@pytest.mark.parametrize("known", [True, False])
def test_the_address_is_said_nowhere_more_than_for_an_email_target(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, known: bool
) -> None:
    seen: dict[str, tuple[list[str], list[str]]] = {}
    for key in ("email", "alt_emails"):
        root = tmp_path / key
        wiki = _seed(root, pages=2)
        address = ADDRESS if known else UNKNOWN
        if known:
            _contact(root, "p9", address)  # a record whose page is missing
        (root / "athenaeum.yaml").write_text(json.dumps(CFG), encoding="utf-8")
        _pending(wiki, [_block(1, _target(key, address))])
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            _run(root, CFG)
        said = [line.count(address) for line in caplog.text.splitlines() if address in line]
        held = [
            line.replace(key, "<key>")
            for path in sorted(wiki.glob("*.md"))
            for line in path.read_text(encoding="utf-8").splitlines()
            if address in line
        ]
        seen[key] = ([str(n) for n in said], held)

    assert seen["alt_emails"] == seen["email"]


def _lists(page: Path, line: str) -> None:
    text = page.read_text(encoding="utf-8")
    page.write_text(text.replace("type: person\n", f"type: person\n{line}\n"), encoding="utf-8")


def test_an_address_whose_person_has_no_page_is_not_given_to_another(
    tmp_path: Path, content_reader: Any
) -> None:
    wiki = _seed(tmp_path, pages=2)
    _contact(tmp_path, "gone", ADDRESS)
    _lists(wiki / "p1-person-1.md", f"alt_emails: [{ADDRESS}]")
    before = _wiki_text(wiki)

    result = _send(tmp_path, content_reader, _target("alt_emails", ADDRESS))

    assert result.reason == "target unresolvable: email-handle-orphan-uid"
    assert _wiki_text(wiki) == before


@pytest.mark.parametrize("key", ["domains", "linkedin_url", "slack_user_ids"])
@pytest.mark.parametrize("value", [ADDRESS, f"mailto:{ADDRESS}", "MAILTO:Jane@X.Test"])
def test_no_page_is_created_from_a_handle_that_holds_an_address(
    tmp_path: Path, content_reader: Any, key: str, value: str
) -> None:
    wiki = _seed(tmp_path, pages=2)
    before = _wiki_text(wiki)

    result = _send(tmp_path, content_reader, _target(key, value))

    assert (result.disposition, result.reason) == (
        "raised-tier",
        "target unresolvable: handle-value-is-an-address",
    )
    assert _wiki_text(wiki) == before


@pytest.mark.parametrize(
    ("listed", "asked"), [("Jane@X.Test", ADDRESS), (ADDRESS, "JANE@x.test ")]
)
def test_an_address_on_a_page_matches_whatever_its_case(
    tmp_path: Path, content_reader: Any, listed: str, asked: str
) -> None:
    wiki = _seed(tmp_path, pages=2)
    _lists(wiki / "p1-person-1.md", f"alt_emails: [{listed}]")

    result = _send(tmp_path, content_reader, _target("alt_emails", asked))

    assert result.disposition == "applied"
    assert len(_wiki_text(wiki)) == 2
