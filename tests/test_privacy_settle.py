# SPDX-License-Identifier: Apache-2.0
"""``athenaeum privacy settle`` and ``holds``, and the reports of held pages (athenaeum#4002)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import provider
from athenaeum.answers import parse_pending_questions
from athenaeum.cli import main
from athenaeum.doctor import check_privacy_holds
from athenaeum.storage import HeldPublicWrite, hold_rows
from athenaeum.storage.markers import POINTER_RE
from tests.privacy_support import (
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    compile_store,
    files_holding,
    leave_undecided_in_the_text,
    ledger_rows,
    note,
    opened,
    page,
    seed,
    text_of,
    two_page_model,
)
from tests.test_privacy_decide import Client, decisions

MATCHED, CLEARED, UNSURE = "ada@home.example.com", "desk@press.example.com", "x@who.example.com"
LINE = f"Old line. {MATCHED} and {CLEARED}."


def tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    pages = {
        PERSON_PAGE: page(PERSON_UID, "person", "Ada Quill", LINE),
        "bbbb0001-fern.md": page("bbbb0001", "company", "Fern", "They print by hand."),
        "bbbb0002-moss.md": page("bbbb0002", "company", "Moss", f"Ask {UNSURE}."),
    }
    return seed(tmp_path / "k", MAPPED, pages=pages)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Client:
    made = Client(decisions({MATCHED: "match", CLEARED: "clear", UNSURE: "unsure"}))
    monkeypatch.setattr(provider, "build_llm_client", lambda *a, **k: made)
    return made


def test_a_dry_run_counts_and_writes_nothing(
    root: Path, client: Client, capsys: pytest.CaptureFixture[str]
) -> None:
    before = tree(root)
    assert main(["privacy", "settle", "--all", "--dry-run", "--json", "--path", str(root)]) == 0
    out = capsys.readouterr().out
    report = json.loads(out)
    assert {p["page"]: p["values"] for p in report["pages"]} == {PERSON_UID: 2, "bbbb0002": 1}
    assert report["values_by_rule"] == {"contact-details/email": 3}
    assert tree(root) == before and client.requests == [] and hold_rows() == []
    for value in (MATCHED, CLEARED, UNSURE):
        assert value not in out


def test_a_dry_run_says_what_the_count_means(
    root: Path, client: Client, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["privacy", "settle", "--all", "--dry-run", "--path", str(root)]
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert "2 page(s) with undecided values" in out and "at least 2 question(s) to it" in out
    assert "these 3 value(s) leave their pages" in out
    (root / "wiki" / "_privacy_clears.jsonl").write_text("{\n", encoding="utf-8")
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert "cannot be read" in out and "question(s)" not in out
    assert "contact-details/email: 3" in out and "unreadable" not in out


@pytest.mark.parametrize("dry", [["--dry-run"], []], ids=["dry", "apply"])
def test_a_page_that_is_not_there_is_an_error(
    root: Path, client: Client, capsys: pytest.CaptureFixture[str], dry: list[str]
) -> None:
    argv = ["privacy", "settle", "--path", str(root), *dry]
    assert main([*argv, "nosuch"]) == 1
    assert "no page" in capsys.readouterr().err and client.requests == []
    assert main([*argv, "bbbb0001-fern.md"]) == 0  # it is there, with nothing to decide


def test_settle_decides_about_every_page(
    root: Path, client: Client, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["privacy", "settle", "--all", "--path", str(root)]) == 0
    out = capsys.readouterr().out
    assert f"{PERSON_UID}: settled" in out and "bbbb0002: settled" in out
    text = text_of(root, PERSON_PAGE)
    assert MATCHED not in text and CLEARED not in text and POINTER_RE.search(text)
    assert files_holding(root / "vault", MATCHED)
    # What a model finds harmless leaves its page too, and the owner is asked.
    assert UNSURE not in text_of(root, "bbbb0002-moss.md") and "2 question(s) for you" in out
    asked_now = parse_pending_questions(root / "wiki" / "_pending_questions.md")
    assert sorted("Moss (bbbb0002)" in q.question for q in asked_now) == [False, True]
    for value in (MATCHED, CLEARED, UNSURE):
        assert value not in out + json.dumps(ledger_rows(root))

    # The settled page is not looked at again.
    asked = len(client.requests)
    assert main(["privacy", "settle", PERSON_UID, "--path", str(root)]) == 0
    assert len(client.requests) == asked


def test_settle_one_page_leaves_the_others(root: Path, client: Client) -> None:
    assert main(["privacy", "settle", PERSON_UID, "--path", str(root)]) == 0
    assert len(client.requests) == 1
    assert UNSURE in text_of(root, "bbbb0002-moss.md")


def test_a_settled_page_can_be_renamed(root: Path, client: Client) -> None:
    text = text_of(root, PERSON_PAGE).encode()
    with opened(root) as store, pytest.raises(HeldPublicWrite):
        store.pages.put("aaaa0001-new-name.md", text)
    assert main(["privacy", "settle", PERSON_UID, "--path", str(root)]) == 0
    with opened(root) as store:
        store.pages.put("aaaa0001-new-name.md", text_of(root, PERSON_PAGE).encode())


def test_settle_without_a_model_writes_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provider, "build_llm_client", lambda *a, **k: None)
    before = tree(root)
    assert main(["privacy", "settle", "--all", "--path", str(root)]) == 1
    assert tree(root) == before


def test_settle_leaves_a_page_alone_when_the_model_does_not_answer(
    root: Path, client: Client
) -> None:
    client._reply = lambda items: "I would rather not say."
    before = tree(root)
    assert main(["privacy", "settle", "bbbb0002", "--path", str(root)]) == 1
    assert {k: v for k, v in tree(root).items() if k in before} == before
    assert not (root / "wiki" / "_pending_questions.md").exists()


def test_the_report_counts_what_waits(
    root: Path, client: Client, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["privacy", "settle", "--all", "--path", str(root)])
    capsys.readouterr()
    assert main(["privacy", "holds", "--path", str(root)]) == 0
    assert "0 wait for a model's answer, 2 for yours" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [[], ["settle"], ["settle", "x", "--all"]])
def test_a_command_that_names_no_work_says_so(root: Path, argv: list[str]) -> None:
    where = ["--path", str(root)] if argv else []
    assert main(["privacy", *argv, *where]) == 2


def _hold(root: Path) -> None:
    with opened(root) as store:
        for _ in range(2):
            with pytest.raises(HeldPublicWrite):
                store.pages.put("cccc0001-new.md", page("cccc0001", "x", "New", LINE).encode())


def test_holds_are_listed_by_page_and_rule(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["privacy", "holds", "--path", str(root)]) == 0
    assert "No page write was held" in capsys.readouterr().out
    _hold(root)
    assert main(["privacy", "holds", "--json", "--path", str(root)]) == 0
    out = capsys.readouterr().out
    (group,) = json.loads(out)["holds"]
    assert (group["page"], group["rule"], group["detector"]) == (
        "cccc0001",
        "contact-details",
        "email",
    )
    assert (group["count"], group["times"]) == (2, 2)
    assert MATCHED not in out and CLEARED not in out


def test_doctor_names_recent_holds(root: Path) -> None:
    assert check_privacy_holds(None) == []
    _hold(root)
    (row,) = check_privacy_holds(None)
    assert row.status == "warn" and row.detail.startswith("1 page(s)")
    assert MATCHED not in repr(row)


def test_the_run_summary_counts_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = seed(tmp_path / "s", MAPPED)
    note(root, 0, page("bbbb0001", "company", "Moss", f"Ask {UNSURE}."))
    leave_undecided_in_the_text(monkeypatch)
    model: Any = two_page_model(**{UNSURE: "unsure"})
    with caplog.at_level("INFO"):
        compile_store(root, model, monkeypatch)
    assert "privacy-holds" in caplog.text and UNSURE not in caplog.text


@pytest.mark.parametrize(
    "command",
    [
        ["privacy", "settle", "--all"],
        ["privacy", "settle", "--all", "--dry-run"],
        ["privacy", "scrub", "--all"],
        ["privacy", "scrub", "--all", "--apply"],
        ["privacy", "holds"],
        ["ingest-answers"],
        ["storage", "move-private"],
        ["storage", "move-private", "--apply"],
    ],
    ids=" ".join,
)
@pytest.mark.parametrize("how", ["empty", "deleted"])
def test_with_the_settings_lost_nothing_goes_on_with_the_defaults(
    root: Path, client: Client, capsys: pytest.CaptureFixture[str], command: list[str], how: str
) -> None:
    with opened(root) as store:  # a write through the store records that it has settings
        store.pages.put("bbbb0003-reed.md", page("bbbb0003", "company", "Reed", "Mats.").encode())
    path = root / "athenaeum.yaml"
    path.unlink() if how == "deleted" else path.write_text("", encoding="utf-8")
    before = tree(root)
    assert main([*command, "--path", str(root)]) != 0
    assert "had settings" in "".join(capsys.readouterr())
    assert tree(root) == before and client.requests == []
