# SPDX-License-Identifier: Apache-2.0
"""A description that opens with an ended job is replaced (athenaeum#4290)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum.cli import main
from athenaeum.models import parse_frontmatter
from athenaeum.page_description import (
    apply_stale_descriptions,
    build_stale_description_report,
)
from athenaeum.search import build_fts5_index, query_fts5_index
from athenaeum.storage import AccessDenied, dir_view, facade_for

ENDED = "Northwind - Coaching & Design"
NEW = "Independent advisor at Vale Advisory."


def _job(org: str, current: str = "false", title: str = "Lead", start: str = "2020-01-01") -> str:
    return (
        f'  - organization_name: "{org}"\n    title: {title}\n'
        f"    current: {current}\n    start_date: '{start}'\n"
    )


HELD = _job("Vale Advisory", "true", "Independent advisor", "2024-10-01")


def _page(
    root: Path,
    description: str = "Program Coach at Northwind with 9 meetings in 24 months.",
    history: str = _job(ENDED) + HELD,
    extra: str = "",
    name: str = "rowan-vale.md",
) -> Path:
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    path = root / "wiki" / name
    line = description
    if not line.startswith("description:"):
        line = f'description: "{description}"'
    path.write_text(
        f"---\ntype: person\nname: Rowan Vale\n{line}\n{extra}"
        f"current_title: Something else\ncurrent_company: Vale Advisory\n"
        f"apollo_employment_history:\n{history}---\nA person.\n",
        encoding="utf-8",
    )
    return path


def _run(root: Path, *extra: str) -> int:
    return main(["description", "backfill", "--stale", "--path", str(root), *extra])


def _meta(page: Path) -> dict:
    return parse_frontmatter(page.read_text(encoding="utf-8"))[0]


@pytest.mark.parametrize(
    "description",
    [
        "Program Coach at Northwind with 9 meetings in 24 months.",
        "Lead at Northwind - Coaching & Design.",
        "Lead at northwind",
        "description: Lead at\n  Northwind.",
        "description: >-\n  Lead at\n  Northwind.",
    ],
    ids=["short-name", "whole-name", "any-case", "folded", "block"],
)
def test_the_held_job_replaces_an_ended_one_and_the_old_text_is_kept(
    description: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = _page(tmp_path, description)
    before, body = parse_frontmatter(page.read_text(encoding="utf-8"))

    assert _run(tmp_path, "--apply") == 0

    after, new_body = parse_frontmatter(page.read_text(encoding="utf-8"))
    assert after == {
        **before,
        "description": NEW,
        "description_previous": before["description"],
        "field_sources": {"description": "script:description-backfill-stale"},
    }
    assert new_body == body
    assert "rowan-vale.md" in capsys.readouterr().out


@pytest.mark.parametrize(
    "description",
    [
        "Founder of Vale, formerly at Northwind.",
        "Met at a Northwind event.",
        "Founder of Vale Advisory at Northwind.",
        "Lead at Northwind Traders.",
        "Lead at Northwind and Sons.",
        "Lead at Northwind, now advising founders.",
        "Lead at Northwind, then Vale Advisory.",
        "Lead at Northwind; board member.",
        "Lead at Northwind as of 2023.",
        "Lead at Northwind, according to a profile.",
        "Northwind was where they met.",
    ],
)
def test_other_mentions_are_listed_for_a_person_and_not_changed(
    description: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = _page(tmp_path, description)
    before = page.read_bytes()

    assert _run(tmp_path, "--apply") == 0
    out = capsys.readouterr().out
    assert page.read_bytes() == before
    assert "needs a person: 1" in out and "rowan-vale.md" not in out

    assert _run(tmp_path, "--needs-person") == 0
    listed = capsys.readouterr().out
    assert "rowan-vale.md (not a known shape): " in listed
    assert "| held: Independent advisor at Vale Advisory" in listed


@pytest.mark.parametrize(
    ("description", "history"),
    [
        ("Advises Retargeting teams at large.", _job("Target") + HELD),
        ("Lead at Targeted.", _job("Target") + HELD),
        ("Lead at Northwind-Smith.", _job(ENDED) + HELD),
        ("Lead at Northwind.", _job(ENDED) + _job(ENDED, "true") + HELD),
        ("Lead at Northwind.", _job(ENDED) + _job("Northwind - Sales", "true") + HELD),
        ("Lead at Northwind.", f'  - organization_name: "{ENDED}"\n' + HELD),
    ],
    ids=["inside-a-word", "longer-word", "hyphenated", "also-held", "same-short-name", "not-said"],
)
def test_a_page_that_names_no_ended_employer_is_not_reported(
    description: str, history: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = _page(tmp_path, description, history)
    before = page.read_bytes()

    assert _run(tmp_path, "--apply", "--needs-person") == 0

    assert page.read_bytes() == before
    assert "rowan-vale.md" not in capsys.readouterr().out


def test_the_job_at_the_current_company_leads_then_the_newest_other(tmp_path: Path) -> None:
    history = (
        _job(ENDED)
        + _job("Old Board", "true", "Member", "2019-01-01")
        + HELD
        + _job("Acme", "true", "Coach", "2025-03-01")
    )
    page = _page(tmp_path, history=history)

    assert _run(tmp_path, "--apply") == 0

    assert _meta(page)["description"] == (
        "Independent advisor at Vale Advisory; Coach at Acme."
    )


@pytest.mark.parametrize(
    ("extra", "history"),
    [
        ("", _job(ENDED)),
        ("", _job(ENDED) + _job("A" * 200, "true")),
        ('description_previous: "Lead at Northwind."\n', None),
        ('field_sources:\n  description: "user:typed"\n', None),
        ('source: "user:typed"\n', None),
        ("retired: true\n", None),
        ("status: folded\n", None),
    ],
    ids=["no-held-job", "would-be-cut", "restored", "user-field", "user-page", "retired", "folded"],
)
def test_pages_this_pass_leaves_alone(extra: str, history: str | None, tmp_path: Path) -> None:
    page = _page(
        tmp_path,
        "Lead at Northwind.",
        history if history is not None else _job(ENDED) + HELD,
        extra,
    )
    before = page.read_bytes()

    assert _run(tmp_path, "--apply") == 0

    assert page.read_bytes() == before


def test_the_first_old_text_is_kept_and_other_field_sources_too(tmp_path: Path) -> None:
    page = _page(
        tmp_path,
        extra='description_previous: "The first one."\n'
        'field_sources:\n  name: "script:x"\n  description: "script:y"\n',
    )

    assert _run(tmp_path, "--apply") == 0

    meta = _meta(page)
    assert meta["description"] == NEW
    assert meta["description_previous"] == "The first one."
    assert meta["field_sources"] == {
        "name": "script:x",
        "description": "script:description-backfill-stale",
    }


def test_crlf_and_the_body_are_kept_byte_for_byte(tmp_path: Path) -> None:
    page = _page(tmp_path)
    body = b"A person.\r\n\r\ntrailing  \r\nno newline"
    text = page.read_bytes().split(b"---\nA person.\n")[0].replace(b"\n", b"\r\n")
    page.write_bytes(text + b"---\r\n" + body)

    assert _run(tmp_path, "--apply") == 0

    written = page.read_bytes()
    assert written.endswith(b"---\r\n" + body)
    assert b"\n" not in written.replace(b"\r\n", b"")
    assert _meta(page)["description"] == NEW


def test_an_edit_that_does_not_read_back_is_not_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A quoted value that carries on at the margin: dropping only its indented
    # lines would leave a broken page.
    page = _page(tmp_path, 'description: "Lead at\nNorthwind."')
    before = page.read_bytes()

    assert _run(tmp_path, "--apply") == 0

    assert page.read_bytes() == before
    assert "unsafe edit: 1" in capsys.readouterr().out


def test_a_page_is_checked_again_before_it_is_written(tmp_path: Path) -> None:
    page = _page(tmp_path)
    report = build_stale_description_report(facade_for(tmp_path, {}))
    assert len(report.assignments) == 1
    page = _page(tmp_path, "Rewritten by hand since.")
    before = page.read_bytes()

    assert apply_stale_descriptions(report) == (
        0,
        ["rowan-vale.md: changed since it was checked"],
    )
    assert page.read_bytes() == before


def test_one_page_that_cannot_be_written_does_not_stop_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pages = [_page(tmp_path, name=f"p{n}.md") for n in range(3)]
    before = pages[1].read_bytes()
    cls = type(dir_view(tmp_path / "wiki").pages)
    put = cls.put

    def refuse_one(self, name, data, **kwargs):
        if name == "p1.md":
            raise AccessDenied("put", "wiki", "no write access")
        return put(self, name, data, **kwargs)

    monkeypatch.setattr(cls, "put", refuse_one)

    assert _run(tmp_path, "--apply") == 1

    captured = capsys.readouterr()
    assert "not written: p1.md: put refused on location 'wiki': no write access" in captured.err
    assert "applied: 2 file(s) written" in captured.out
    assert pages[1].read_bytes() == before
    assert _meta(pages[2])["description"] == NEW


def test_a_caller_who_is_refused_gets_a_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _page(tmp_path)

    def refuse(*args, **kwargs):
        raise AccessDenied("lock", "wiki", "this role may not write")

    monkeypatch.setattr("athenaeum._cmd_description._acquire_or_exit", refuse)

    assert _run(tmp_path, "--apply") == 1
    assert "error: not allowed for this caller: lock refused" in capsys.readouterr().err


def test_a_dry_run_lists_the_page_and_a_second_run_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = _page(tmp_path)
    before = page.read_bytes()

    assert _run(tmp_path) == 0
    out = capsys.readouterr().out
    assert page.read_bytes() == before
    assert "stale descriptions: 1" in out and "dry run: nothing written" in out
    assert f"{NEW!r}" in out

    assert _run(tmp_path, "--apply") == 0
    once = page.read_bytes()
    capsys.readouterr()
    assert _run(tmp_path, "--apply") == 0
    assert page.read_bytes() == once
    assert "stale descriptions: 0" in capsys.readouterr().out


def test_the_next_index_refresh_serves_the_new_text(tmp_path: Path) -> None:
    root, cache = tmp_path / "knowledge", tmp_path / "cache"
    _page(root)
    store = facade_for(root, {})
    build_fts5_index(store, cache)
    assert query_fts5_index("independent advisor", cache) == []

    assert _run(root, "--apply") == 0
    build_fts5_index(store, cache)

    assert [hit[0] for hit in query_fts5_index("independent advisor", cache)] == [
        "rowan-vale.md"
    ]


def _case(
    tmp_path: Path,
    description: str,
    history: str = "",
    extra: str = "",
    company: str = "",
) -> str | None:
    """The description after a run, or ``None`` when the page is untouched."""
    (tmp_path / "wiki").mkdir(exist_ok=True)
    page = tmp_path / "wiki" / "p.md"
    page.write_text(
        f"---\ntype: person\nname: R\ndescription: {json.dumps(description)}\n{extra}"
        f"{company}apollo_employment_history:\n"
        f"{history or _job('Northwind') + _job('Vale', 'true', 'Director')}---\nBody.\n",
        encoding="utf-8",
    )
    before = page.read_bytes()
    assert _run(tmp_path, "--apply") == 0
    return None if page.read_bytes() == before else _meta(page)["description"]


@pytest.mark.parametrize(
    "description",
    [
        "Founder of Kestrel Forge, formerly at Northwind.",
        "Met at a Northwind event in 2019; lives in Lisbon.",
        "CEO of Brightwater since Nov 2026 after leaving Northwind.",
        "Partner at Northwind Ventures.",
        "Partner at Northwind-Smith.",
        "Met at Northwind in 2019 and has two kids.",
        "Met at Northwind.",
        "Introduced by Ana at Northwind.",
        "Worked at Northwind until 2019.",
        "Friend of Ana's, spoke at Northwind twice.",
        "Lead at Northwind and founder of Kestrel Forge.",
        "Lead at Northwind, founder of Kestrel Forge.",
        "Lead at Northwind, Founder of Kestrel Forge.",
        "Lead at Northwind. Founder of Kestrel Forge.",
        "Lead at Northwind & co-host of the Forge podcast.",
        "Lead at Northwind | Angel investor",
        "Lead at Northwind (also runs Kestrel Forge).",
        "Lead at Northwind who also chairs Kestrel Forge.",
        "Lead at Northwind, currently founder of Kestrel Forge.",
        "Lead at Northwind then CEO at Brightwater.",
        "Lead at Northwind until 2023, CEO at Brightwater.",
        "Lead at Northwind before founding Kestrel Forge.",
        "Lead at Northwind and at Kestrel Forge.",
        "Lead at Northwind / Kestrel Forge",
        "Lead at Northwind of Texas.",
        "Lead at Northwind for Good.",
        "Lead at Northwind for good.",
        "Lead at Northwind bank.",
        "Lead at Northwind Bank.",
        "Lead at Northwind's rival, Eastwind.",
        "Lead at Northwind\u2019s rival.",
        "Not at Northwind.",
        "No longer at Northwind.",
        "Ex-Lead at Northwind, writes novels.",
        "Husband of a lead at Northwind.",
        "R is a friend at Northwind.",
    ],
)
def test_anything_but_a_known_shape_stays(description: str, tmp_path: Path) -> None:
    assert _case(tmp_path, description) is None


@pytest.mark.parametrize(
    "description",
    [
        "Lead at Northwind.",
        "Lead at Northwind",
        "lead   at NORTHWIND!",
        "R is a Lead at Northwind.",
        "R is the lead at Northwind, Inc.",
        "Program Manager at Northwind with 9 meetings in 24 months.",
        "Coach at Northwind with 1 meeting and 3 emails exchanged in 2 months "
        "prior to May 2026.",
    ],
)
def test_a_known_shape_is_replaced(description: str, tmp_path: Path) -> None:
    assert _case(tmp_path, description) == "Director at Vale."


@pytest.mark.parametrize(
    ("description", "ended", "held", "new"),
    [
        ("Analyst at Smith.", "Smith, Jones & Partners", "Vale", None),
        ("Teacher at Washington state archive.", "Washington, DC Schools", "Vale", None),
        ("Lead at Acme.", "Acme Inc.", "Vale", "Director at Vale."),
        ("Lead at Acme, Inc.", "Acme", "Vale", "Director at Vale."),
        ("Lead at Acme.", "Acme", "Acme Labs", "Director at Acme Labs."),
        ("Lead at Acme Labs.", "Acme", "Acme Labs", None),
        ("Lead at Acme.", "Acme Labs", "Acme, Inc.", None),
        ("Speaker at target practice events.", "Target", "Vale", None),
        ("Coach at self help groups.", "Self", "Vale", None),
        ("Advisor at large, Lisbon.", "Large", "Vale", None),
    ],
)
def test_which_organisation_is_named(
    description: str, ended: str, held: str, new: str | None, tmp_path: Path
) -> None:
    history = _job(ended) + _job(held, "true", "Director")
    assert _case(tmp_path, description, history) == new


_VALE = _job("Vale", "true", "Coach")


@pytest.mark.parametrize(
    ("held", "company", "new"),
    [
        (
            _job("Vale", "true", "Coach", "2024-01-01")
            + _job("Vale", "true", "Board member", "2025-01-01"),
            "",
            "Board member at Vale; Coach at Vale.",
        ),
        (
            _job("Vale", "true", "Coach", "2024-01-01")
            + _job("VALE, Inc.", "true", "coach", "2025-01-01"),
            "",
            "coach at VALE, Inc..",
        ),
        (_job("Vale", "true", "Head at Large"), "", "Head at Large at Vale."),
        (_job("Alumni Club", "true", "Member", "2009-01-01"), "Newco", None),
        (_VALE + "    end_date: 2021-01-01\n", "", None),
        (_job("Vale", "true", "Coach", "2099-01-01"), "", None),
        (_job("Vale", "'true'", "Coach"), "", None),
        (_job("", "true", "Coach"), "", None),
        (_VALE, "Vale, Inc.", "Coach at Vale."),
    ],
    ids=[
        "two-jobs",
        "two-spellings",
        "at-in-title",
        "company-not-held",
        "ended-date",
        "not-started",
        "string-true",
        "no-organisation",
        "company-held",
    ],
)
def test_which_jobs_the_new_text_names(
    held: str, company: str, new: str | None, tmp_path: Path
) -> None:
    line = f"current_company: {company}\n" if company else ""
    got = _case(tmp_path, "Lead at Northwind.", _job("Northwind") + held, company=line)
    assert got == (new.replace("..", ".") if new else None)


@pytest.mark.parametrize(
    ("extra", "rewritten"),
    [
        ("field_sources:\n  name: 'script:x'\n", True),
        ("field_sources:\n  description: 'claude:tier3'\n", True),
        ("source: 'user:x'\nfield_sources:\n  description: 'script:y'\n", True),
        ("source: 'script:import'\n", True),
        ("description_previous:\n", True),
        ("field_sources: {description: 'user:typed'}\n", False),
        ("field_sources:\n  - description\n", False),
        ("field_sources:\n  description:\n    type: user\n    ref: x\n", False),
        ("field_sources:\n  description:\n    type: script\n    ref: y\n", False),
        ("field_sources:\n  description: 'User:typed'\n", False),
        ("field_sources:\n  description: 'witnessed:abc'\n", False),
        ("field_sources:\n  description: 'manual:me'\n", False),
        ("source: ['user:typed']\n", False),
        ("source:\n  type: user\n", False),
    ],
)
def test_only_a_machines_text_is_rewritten(
    extra: str, rewritten: bool, tmp_path: Path
) -> None:
    got = _case(tmp_path, "Lead at Northwind.", extra=extra)
    assert got == ("Director at Vale." if rewritten else None)


def test_front_matter_that_would_not_read_back_is_not_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A quoted key is not found by the textual edit, so the old value would win.
    extra = "field_sources:\n  \"description\": 'script:z'\n"

    assert _case(tmp_path, "Lead at Northwind.", extra=extra) is None
    assert "unsafe edit: 1" in capsys.readouterr().out


@pytest.mark.parametrize(
    "title", ["Board member", "Trustee", "Advisor", "Volunteer coach", "Member"]
)
def test_only_side_roles_and_no_current_company_is_left_to_a_person(
    title: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    history = _job("Northwind") + _job("Vale", "true", title)

    assert _case(tmp_path, "Lead at Northwind.", history) is None
    assert _run(tmp_path, "--needs-person") == 0
    assert "only board, advisory, member or volunteer roles" in capsys.readouterr().out


def test_an_employer_outranks_two_newer_side_roles(tmp_path: Path) -> None:
    history = (
        _job("Northwind")
        + _job("Vale", "true", "Director", "2020-01-01")
        + _job("Club", "true", "Member", "2025-01-01")
        + _job("Trust", "true", "Trustee", "2026-01-01")
    )

    got = _case(tmp_path, "Lead at Northwind.", history, company="current_company: Vale\n")

    assert got == "Director at Vale; Trustee at Trust."


@pytest.mark.parametrize("source", ["linkedin:rowan", "google:contacts"])
def test_an_imported_profile_text_is_left(source: str, tmp_path: Path) -> None:
    assert _case(tmp_path, "Lead at Northwind.", extra=f"source: '{source}'\n") is None


def test_both_lists_show_the_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _page(tmp_path, "Lead at Northwind.", extra="source: 'script:import'\n")
    _page(tmp_path, "Met at Northwind.", extra="source: 'user:me'\n", name="q.md")

    assert _run(tmp_path, "--needs-person") == 0

    lines = capsys.readouterr().out.splitlines()
    changed = next(x for x in lines if x.startswith("  rowan-vale.md: "))
    left = next(x for x in lines if x.startswith("  q.md ("))
    assert changed.endswith("source: script:import")
    assert left.endswith("source: user:me")


def test_only_the_approved_list_is_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pages = {
        n: _page(tmp_path, "Lead at Northwind.", name=f"{n}.md")
        for n in ("any", "exact", "other", "unlisted")
    }
    before = {n: p.read_bytes() for n, p in pages.items()}
    listed = tmp_path / "approved.txt"
    listed.write_text(
        f"# approved\nany.md\nexact.md\t{NEW}\nother.md\tSomething else.\nmissing.md\n\n",
        encoding="utf-8",
    )

    assert _run(tmp_path, "--apply", "--only", str(listed)) == 1

    out = capsys.readouterr().out
    assert _meta(pages["any"])["description"] == NEW
    assert _meta(pages["exact"])["description"] == NEW
    assert pages["other"].read_bytes() == before["other"]
    assert pages["unlisted"].read_bytes() == before["unlisted"]
    assert "applied: 2 file(s) written" in out
    assert "other.md (would now get " in out
    assert "unlisted.md (not in the list)" in out
    assert "listed, not written: missing.md: no such page" in out
    assert "listed, not written: other.md: would now get " in out
    assert "listed, not written: any.md" not in out
    assert "listed, not written: unlisted.md" not in out


def test_a_list_that_cannot_be_read_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = _page(tmp_path)
    before = page.read_bytes()

    assert _run(tmp_path, "--apply", "--only", str(tmp_path / "none.txt")) == 1
    assert page.read_bytes() == before
    assert "cannot read the list" in capsys.readouterr().err


def test_a_page_that_changed_since_the_list_is_not_written(tmp_path: Path) -> None:
    _page(tmp_path)
    report = build_stale_description_report(facade_for(tmp_path, {}))
    page = _page(tmp_path, history=_job(ENDED) + _job("Vale Advisory", "true", "Director"))
    before = page.read_bytes()

    assert apply_stale_descriptions(report) == (
        0,
        ["rowan-vale.md: changed since it was checked"],
    )
    assert page.read_bytes() == before


def _two_folders(root: Path) -> tuple[Path, Path]:
    top = _page(root, "Lead at Northwind.", name="p.md")
    (root / "wiki" / "people").mkdir()
    below = _page(root, "Lead at Northwind.", name="people/p.md")
    return top, below


@pytest.mark.parametrize("name", ["p.md", "people/p.md"])
def test_a_list_names_a_page_by_its_path_below_the_wiki(name: str, tmp_path: Path) -> None:
    top, below = _two_folders(tmp_path)
    before = {top: top.read_bytes(), below: below.read_bytes()}
    listed = tmp_path / "approved.txt"
    listed.write_text(f"{name}\n", encoding="utf-8")

    assert _run(tmp_path, "--apply", "--only", str(listed)) == 0

    written = [p for p in (top, below) if p.read_bytes() != before[p]]
    assert written == [top if name == "p.md" else below]


def test_both_lists_name_a_page_by_its_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _two_folders(tmp_path)
    _page(tmp_path, "Met at Northwind.", name="people/q.md")

    assert _run(tmp_path, "--needs-person") == 0

    out = capsys.readouterr().out
    assert "  people/p.md: " in out and "  people/q.md (" in out


@pytest.mark.parametrize(
    "text", ["rowan-vale.md\nrowan-vale.md\n", "rowan-vale.md\t\n", "rowan-vale.md\t  \n"]
)
def test_a_faulty_list_writes_nothing(
    text: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = _page(tmp_path)
    before = page.read_bytes()
    listed = tmp_path / "approved.txt"
    listed.write_text(text, encoding="utf-8")

    assert _run(tmp_path, "--apply", "--only", str(listed)) == 2

    assert page.read_bytes() == before
    assert "nothing was written" in capsys.readouterr().err


def test_a_list_saved_with_a_byte_order_mark_is_read(tmp_path: Path) -> None:
    page = _page(tmp_path)
    listed = tmp_path / "approved.txt"
    listed.write_text("rowan-vale.md\n", encoding="utf-8-sig")

    assert _run(tmp_path, "--apply", "--only", str(listed)) == 0

    assert _meta(page)["description"] == NEW


@pytest.mark.parametrize(
    ("description", "extra", "why"),
    [
        ("Met at Northwind.", "", "not a known shape"),
        ("Lead at Northwind.", "source: 'user:me'\n", "(source: user:me)"),
    ],
    ids=["for-a-person", "user-source"],
)
def test_a_listed_page_left_alone_is_named_with_the_reason(
    description: str,
    extra: str,
    why: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    page = _page(tmp_path, description, extra=extra)
    before = page.read_bytes()
    listed = tmp_path / "approved.txt"
    listed.write_text("rowan-vale.md\n", encoding="utf-8")

    assert _run(tmp_path, "--apply", "--only", str(listed)) == 1

    assert page.read_bytes() == before
    line = next(
        x for x in capsys.readouterr().out.splitlines() if "listed, not written:" in x
    )
    assert "rowan-vale.md" in line and why in line


def test_a_folder_given_as_the_list_gets_a_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _page(tmp_path)

    assert _run(tmp_path, "--apply", "--only", ".") == 1

    assert "cannot read the list .: it is a folder" in capsys.readouterr().err
