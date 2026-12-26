# SPDX-License-Identifier: Apache-2.0
"""A description that opens with an ended job is replaced (athenaeum#4290)."""

from __future__ import annotations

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
        f"current_title: Something else\ncurrent_company: Elsewhere Co\n"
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
    assert "rowan-vale.md (needs a person)" in capsys.readouterr().out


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


def test_the_new_text_names_two_held_jobs_newest_first(tmp_path: Path) -> None:
    history = (
        _job(ENDED)
        + _job("Old Board", "true", "Member", "2019-01-01")
        + HELD
        + _job("Acme", "true", "Coach", "2025-03-01")
    )
    page = _page(tmp_path, history=history)

    assert _run(tmp_path, "--apply") == 0

    assert _meta(page)["description"] == (
        "Coach at Acme; Independent advisor at Vale Advisory."
    )


@pytest.mark.parametrize(
    ("extra", "history"),
    [
        ("", _job(ENDED)),
        ("", _job(ENDED) + _job("A" * 200, "true")),
        ('description_previous: "Program Coach at Northwind."\n', None),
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
        "Program Coach at Northwind.",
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

    assert apply_stale_descriptions(report) == (0, [])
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
