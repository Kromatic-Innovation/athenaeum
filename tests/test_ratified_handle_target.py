# SPDX-License-Identifier: Apache-2.0
"""A handle target finds a page written since the registry was compiled."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from athenaeum.corrections import load_registry, process_correction_record
from athenaeum.models import parse_frontmatter
from athenaeum.storage import facade_for
from tests.store_support import wiki_index
from tests.test_ingest_answers_pass_4184 import CONFIG, _block, _pending, _run, _seed

KEY = "apollo_organization_id"
CFG: dict[str, Any] = {
    "librarian": {
        "corrections": {
            "fields": {
                **CONFIG["librarian"]["corrections"]["fields"],
                "name": {"shape": "scalar", "writers": ["svc"]},
            }
        }
    }
}
# An id that reads as a number in places, and one that is all digits.
IDS = ["54e1f00d0000000000000abc", "123456789012345678901234"]


def _company(wiki: Path, ident: str, uid: str = "c0ffee0000000001", extra: str = "") -> Path:
    """A page as an earlier correction from the writer left it: named by its id."""
    path = wiki / f"{uid}-{ident}.md"
    path.write_text(
        f"---\nuid: {uid}\ntype: company\nname: '{ident}'\nsource: api:vendor\n"
        f"{KEY}: '{ident}'\nfield_sources:\n  {KEY}: api:vendor\n"
        f"created: '2026-04-01'\nupdated: '2026-04-01'\n{extra}---\n",
        encoding="utf-8",
    )
    return path


def _held_name(wiki: Path, ident: str) -> Path:
    target = {"handle": {KEY: ident}, "type": "company"}
    return _pending(wiki, [_block(1, target, field="name", value="Zebra Works")])


def _name(path: Path) -> str:
    return str(parse_frontmatter(path.read_text(encoding="utf-8"))[0]["name"])


@pytest.mark.parametrize("registry", ["no registry", "a registry without it", "a person only"])
@pytest.mark.parametrize("ident", IDS)
def test_a_ratified_correction_reaches_a_page_the_registry_does_not_list(
    tmp_path: Path, registry: str, ident: str
) -> None:
    wiki = _seed(tmp_path, pages=2)
    page = _company(wiki, ident)
    # A person page naming the same organisation.
    person = wiki / "p1-person-1.md"
    text = person.read_text(encoding="utf-8")
    person.write_text(text.replace("type: person\n", f"type: person\n{KEY}: '{ident}'\n"))
    if registry != "no registry":
        entities = {}
        if registry == "a person only":
            entities = {"p1": {"type": "person", "name": "P", "handles": {KEY: ident}}}
        (tmp_path / "registry.json").write_text(json.dumps({"entities": entities}))
    pending = _held_name(wiki, ident)

    report = _run(tmp_path, CFG)

    assert (report.held, report.corrections_applied) == (0, 1)
    assert _name(page) == "Zebra Works"
    assert len(list(wiki.glob("*.md"))) == 5  # two people, the company, queue, archive
    assert "[x]" not in pending.read_text(encoding="utf-8")


def test_a_block_already_held_is_applied_by_the_next_pass(tmp_path: Path) -> None:
    wiki = _seed(tmp_path, pages=2)
    pending = _held_name(wiki, IDS[0])
    first = _run(tmp_path, CFG)
    assert first.held == 1
    assert "no longer resolves" in pending.read_text(encoding="utf-8")
    page = _company(wiki, IDS[0])

    second = _run(tmp_path, CFG)

    assert (second.held, second.corrections_applied) == (0, 1)
    assert _name(page) == "Zebra Works"


def test_two_company_pages_of_one_id_stay_held(tmp_path: Path) -> None:
    wiki = _seed(tmp_path, pages=2)
    one = _company(wiki, IDS[0])
    two = _company(wiki, IDS[0], uid="c0ffee0000000002")
    _held_name(wiki, IDS[0])

    report = _run(tmp_path, CFG)

    assert report.held == 1
    assert _name(one) == _name(two) == IDS[0]


def _send(tmp_path: Path, content_reader: Any, field: str, value: str) -> Any:
    """One correction by handle, as a later batch of the same writer sends it."""
    record = {
        "record": "correction",
        "target": {"handle": {KEY: IDS[0]}, "type": "company"},
        "op": "set",
        "field": field,
        "value": value,
        "source": "api:vendor",
        "observed_at": date.today().isoformat(),
    }
    store = facade_for(tmp_path)
    return process_correction_record(
        record,
        {"schema_version": 1, "submitter": "svc", "defaults": {}},
        index=wiki_index(tmp_path / "wiki", reader=content_reader),
        store=store,
        registry_entities=load_registry(store),
        config=CFG,
    )


@pytest.mark.parametrize("first", ["name", "title"])
def test_a_name_replaces_the_handle_a_create_seeded_it_with(
    tmp_path: Path, content_reader: Any, first: str
) -> None:
    (tmp_path / "wiki").mkdir()
    cfg_fields = CFG["librarian"]["corrections"]["fields"]
    cfg_fields["title"] = {"shape": "scalar", "writers": ["svc"]}
    if first == "title":
        assert _send(tmp_path, content_reader, "title", "Makers").disposition == "applied"

    result = _send(tmp_path, content_reader, "name", "Zebra Works")

    [page] = (tmp_path / "wiki").glob("*.md")
    assert result.disposition == "applied"
    assert _name(page) == "Zebra Works"


def test_a_name_someone_gave_is_still_weighed(tmp_path: Path, content_reader: Any) -> None:
    (tmp_path / "wiki").mkdir()
    assert _send(tmp_path, content_reader, "name", "Zebra Works").disposition == "applied"

    result = _send(tmp_path, content_reader, "name", "Yak Works")

    [page] = (tmp_path / "wiki").glob("*.md")
    assert _name(page) in ("Zebra Works", "Yak Works")
    assert "own handle" not in result.reason
