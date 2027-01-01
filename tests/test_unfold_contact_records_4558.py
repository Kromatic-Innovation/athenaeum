# SPDX-License-Identifier: Apache-2.0
"""Taking back a merge takes back the fold of its contact records (athenaeum#4558).

Every person, organisation and address here is invented."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from athenaeum import pii
from athenaeum.cli import main
from athenaeum.contact_record_check import check_marks
from athenaeum.contact_record_undo import undo_contact_folds
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import ConflictError, DirView, load_config
from tests.privacy_support import MAPPED, opened, page, seed
from tests.test_suspect_records_4517 import _moved_whole, merge

ADA, JOE, BOB = "aaaa0001", "aaaa0003", "aaaa0005"
PAGES = {
    ADA: f"{ADA}-ada-quill.md",
    JOE: f"{JOE}-joe-brown.md",
    BOB: f"{BOB}-bob-green.md",
}
HERS, HIS, BOBS = "ada@home.example.com", "joe@home.example.com", "bob@home.example.com"
SHARED, NEW = "office@home.example.com", "new@home.example.com"
MARK = {"value": True, "reason": "asked us", "date": "2024-01-02"}
ENDED = [{"identifier": HERS, "valid_until": "2020-01-01"}]
ALL: dict[str, Any] = {
    "emails": [HERS, SHARED],
    "phones": ["+1 555 0100"],
    "do_not_email": MARK,
    "identifier_validity": ENDED,
    "contact_classification": [{"identifier": HERS, "usage_class": "observed"}],
    "sections": {"notes": {"first": {"text": "Private words."}}},
    "role": "chair",
    "tags": ["b"],
}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    names = {ADA: "Ada Quill", JOE: "Joe Brown", BOB: "Bob Green"}
    pages = {PAGES[uid]: page(uid, "person", name) for uid, name in names.items()}
    path = seed(tmp_path / "k", MAPPED, pages=pages)
    (path / "vault").mkdir(exist_ok=True)
    return path


def record(root: Path, name: str, uid: str, body: str = "", /, **fields: Any) -> Path:
    path = root / "vault" / name
    text = render_frontmatter({"uid": uid, "pii": True, **fields}) + "\n" + body
    path.write_text(text, encoding="utf-8")
    return path


def fields(path: Path) -> dict[str, Any]:
    return parse_frontmatter(path.read_text(encoding="utf-8"))[0]


def edit(path: Path, **changes: Any) -> None:
    """Change fields of a record as its owner or a run does; ``None`` takes one off."""
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    meta = {k: v for k, v in {**meta, **changes}.items() if v is not None}
    path.write_text(render_frontmatter(meta) + body, encoding="utf-8")


def vault(root: Path) -> dict[str, str]:
    """Every contact record, live or put away, by name."""
    files = sorted((root / "vault").glob("*.md*"))
    return {path.name: path.read_text(encoding="utf-8") for path in files}


def unfold(root: Path, uid: str, *more: str) -> int:
    command = ["decisions", "unfold", PAGES[uid].removesuffix(".md"), "--path", str(root)]
    return main([*command, *(more or ("--apply",))])


def repair(root: Path) -> None:
    assert main(["repair", "--contact-records", "--apply", "--knowledge-root", str(root)]) == 0


def is_live(root: Path, uid: str) -> bool:
    return "status: folded" not in (root / "wiki" / PAGES[uid]).read_text(encoding="utf-8")


def says(text: str) -> tuple[dict[str, Any], str]:
    meta, body = parse_frontmatter(text)
    return meta, body.strip()


# --- the plain undo ---


@pytest.mark.parametrize("since", [False, True], ids=["untouched", "changed-since"])
def test_the_records_are_as_they_were(root: Path, since: bool) -> None:
    hers = record(root, "ada.md", ADA, "By hand.\n", **ALL)
    his = record(root, "joe.md", JOE, "His.\n", emails=[HIS, SHARED], role="author", tags=["a"])
    before = {name: says(text) for name, text in vault(root).items()}
    merge(root, PAGES[ADA], PAGES[JOE])
    assert not hers.exists() and HERS in his.read_text(encoding="utf-8")
    if since:
        meta = fields(his)
        phones = [*meta["phones"], "+1 555 0199"]
        edit(his, emails=[*meta["emails"], NEW], phones=phones, city="Rye")
    assert unfold(root, ADA) == 0
    after = {name: says(text) for name, text in vault(root).items()}
    if since:
        assert after["joe.md"][0].pop("city") == "Rye"
        assert after["joe.md"][0].pop("phones") == ["+1 555 0199"]
        after["joe.md"][0]["emails"].remove(NEW)
    assert after == before


def test_a_record_that_was_made_for_the_fold_goes_with_it(root: Path) -> None:
    record(root, "ada.md", ADA, "By hand.\n", **ALL)
    merge(root, PAGES[ADA], PAGES[JOE])
    assert HERS in (root / "vault" / f"{JOE}.md").read_text(encoding="utf-8")
    assert unfold(root, ADA) == 0
    assert [name for name in vault(root) if name.endswith(".md")] == ["ada.md"]
    assert HERS not in vault(root)[f"{JOE}.md.retired"]


def test_an_empty_field_the_fold_added_goes_with_it(root: Path) -> None:
    record(root, "ada.md", ADA, emails=[HERS], role=None)
    his = record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    assert "role" in fields(his)
    assert unfold(root, ADA) == 0
    assert "role" not in fields(his)


def test_a_field_he_filled_in_since_is_his(root: Path) -> None:
    record(root, "ada.md", ADA, emails=[HERS], role=None)
    his = record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    edit(his, role="clerk")
    assert unfold(root, ADA) == 0
    assert fields(his)["role"] == "clerk" and is_live(root, ADA)


def test_every_record_of_the_person_comes_back(root: Path) -> None:
    record(root, "ada.md", ADA, "One.\n", emails=[HERS])
    record(root, "ada-work.md", ADA, "Two.\n", emails=[SHARED], do_not_email=MARK)
    record(root, "joe.md", JOE, "His.\n", emails=[HIS])
    before = {name: says(text) for name, text in vault(root).items()}
    merge(root, PAGES[ADA], PAGES[JOE])
    assert unfold(root, ADA) == 0
    assert {name: says(text) for name, text in vault(root).items()} == before


def test_an_end_the_fold_replaced_is_back(root: Path) -> None:
    still = {"identifier_validity": [{"identifier": HERS, "valid_until": None}]}
    record(root, "ada.md", ADA, emails=[HERS], identifier_validity=ENDED)
    his = record(root, "joe.md", JOE, emails=[HERS], **still)
    own = record(root, "joe-old.md", BOB, emails=[BOBS], identifier=BOBS, valid_until="2020-01-01")
    merge(root, PAGES[ADA], PAGES[JOE])
    assert fields(his)["identifier_validity"] == ENDED
    assert unfold(root, ADA) == 0
    assert fields(his)["identifier_validity"] == still["identifier_validity"]
    merge(root, PAGES[ADA], PAGES[BOB])
    assert unfold(root, ADA) == 0
    assert fields(own)["valid_until"] == "2020-01-01" and fields(own)["emails"] == [BOBS]


def test_a_name_that_is_taken_is_left_alone(root: Path) -> None:
    record(root, "ada.md", ADA, emails=[HERS])
    record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    other = record(root, "ada.md", BOB, emails=[BOBS]).read_text(encoding="utf-8")
    assert unfold(root, ADA) == 0
    assert vault(root)["ada.md"] == other
    assert fields(root / "vault" / "ada-2.md")["emails"] == [HERS]


ODD_KEYS = [
    {date(2024, 1, 2): {"text": "On that day."}},
    {date(2024, 1, 2): 1, "b": 2, 3: date(2024, 1, 2), True: [{4: 5, "c": None}]},
]


@pytest.mark.parametrize("keys", ODD_KEYS, ids=["dates", "mixed"])
@pytest.mark.parametrize("name", ["sections", "do_not_email", "contact_classification"])
def test_keys_that_are_no_text(root: Path, keys: dict[Any, Any], name: str) -> None:
    """YAML reads an unquoted date or number as one, also as a key."""
    value: Any = {**keys, "value": True} if name == "do_not_email" else keys
    if name == "contact_classification":
        value = [{"identifier": HERS, "usage_class": "observed", **keys}]
    more = {"emails": [HERS], "do_not_email": MARK, name: value}
    record(root, "ada.md", ADA, "By hand.\n", **more)
    his = record(root, "joe.md", JOE, "His.\n", emails=[HIS], sections={"a": {1: 2, "b": 3}})
    before = {name: says(text) for name, text in vault(root).items()}
    merge(root, PAGES[ADA], PAGES[JOE])
    assert pii.do_not_email_state(fields(his)).marked and HERS in fields(his)["emails"]
    assert unfold(root, ADA) == 0
    assert {name: says(text) for name, text in vault(root).items()} == before


@pytest.mark.parametrize("error", [TypeError, KeyError, AttributeError, ConflictError])
def test_a_record_that_cannot_be_folded_does_not_stop_the_next(
    root: Path, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    from athenaeum import contact_record_fold

    record(root, "ada-1.md", ADA, emails=[HERS])
    record(root, "ada-2.md", ADA, emails=[SHARED], do_not_email=MARK)
    his = record(root, "joe.md", JOE, emails=[HIS])
    real = contact_record_fold.fold_contact_record

    def fold(where: Any, path: Path, **more: Any) -> Any:
        if path.name == "ada-1.md":
            raise error("x")
        return real(where, path, **more)

    monkeypatch.setattr(contact_record_fold, "fold_contact_record", fold)
    merge(root, PAGES[ADA], PAGES[JOE])
    assert fields(his)["do_not_email"] == MARK and "ada-1.md" in vault(root)


def test_a_paragraph_of_its_own_below_the_folded_text_stays(root: Path) -> None:
    record(root, "ada.md", ADA, "By hand.\n", emails=[HERS])
    his = record(root, "joe.md", JOE, "His.\n", emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    his.write_text(his.read_text(encoding="utf-8") + "\nAbout him.\n", encoding="utf-8")
    assert unfold(root, ADA) == 0
    assert says(his.read_text(encoding="utf-8"))[1] == "His.\n\nAbout him."


# --- marks and facts from after the fold ---


def test_a_mark_from_after_the_fold_is_on_both(root: Path) -> None:
    hers = record(root, "ada.md", ADA, emails=[HERS])
    his = record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    edit(his, do_not_email=MARK)
    assert unfold(root, ADA) == 0
    assert fields(hers)["do_not_email"] == fields(his)["do_not_email"] == MARK


@pytest.mark.parametrize("now", [None, {"value": True, "reason": "spam"}], ids=["off", "other"])
def test_a_mark_that_was_changed_since(root: Path, now: Any) -> None:
    hers = record(root, "ada.md", ADA, emails=[HERS], do_not_email=MARK)
    his = record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    edit(his, do_not_email=now)
    assert unfold(root, ADA) == 0
    assert fields(hers)["do_not_email"] == MARK and fields(his).get("do_not_email") == now


def test_a_bare_mark_that_may_be_about_either_stays_on_both(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hers = record(root, "ada.md", ADA, emails=[HERS], do_not_email=True)
    his = record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    edit(his, do_not_email=True, do_not_email_reason="he asked")
    capsys.readouterr()
    assert unfold(root, ADA) == 0
    assert fields(hers)["do_not_email"] is fields(his)["do_not_email"] is True
    assert "on the records of both" in capsys.readouterr().out


def test_a_bare_mark_on_an_untouched_record_goes_back(root: Path) -> None:
    record(root, "ada.md", ADA, emails=[HERS], do_not_email=True)
    his = record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    assert unfold(root, ADA) == 0 and "do_not_email" not in fields(his)


@pytest.mark.parametrize("address_taken_off", [False, True])
@pytest.mark.parametrize("name", ["identifier_validity", "contact_classification"])
def test_an_older_fact_of_his_does_not_take_the_place_of_hers(
    root: Path, name: str, address_taken_off: bool
) -> None:
    """He had an open entry, or a weaker class, for her address."""
    hers, his = (
        ({"valid_until": "2020-01-01"}, {"valid_until": None})
        if name == "identifier_validity"
        else ({"usage_class": "observed"}, {"usage_class": "provider"})
    )
    record(root, "ada.md", ADA, emails=[HERS], **{name: [{"identifier": HERS, **hers}]})
    mails = [HIS, HERS] if address_taken_off else [HIS]
    joe = record(root, "joe.md", JOE, emails=mails, **{name: [{"identifier": HERS, **his}]})
    before = {name: says(text) for name, text in vault(root).items()}
    merge(root, PAGES[ADA], PAGES[JOE])
    if address_taken_off:
        edit(joe, emails=[HIS])
        folded = vault(root)
        assert unfold(root, ADA) == 1 and vault(root) == folded
        edit(joe, emails=mails)
    assert unfold(root, ADA) == 0
    assert {name: says(text) for name, text in vault(root).items()} == before


# --- it cannot tell ---


def _no_note(root: Path) -> None:
    path = root / "vault" / "ada.md.retired"
    edit(path, fold_undo=None)


def _field_changed(root: Path) -> None:
    edit(root / "vault" / "joe.md", role="treasurer")


def _text_changed(root: Path) -> None:
    path = root / "vault" / "joe.md"
    path.write_text(path.read_text(encoding="utf-8").replace("By hand.", "By me."))


def _gone(root: Path) -> None:
    (root / "vault" / "joe.md").rename(root / "vault" / "joe-brown.md")


def _broken(root: Path) -> None:
    (root / "vault" / "x.md.retired").write_text("---\nuid: [\n---\n")


def _his_broken(root: Path) -> None:
    (root / "vault" / "joe.md").rename(root / "vault" / f"{JOE}.md")
    path = root / "vault" / "ada.md.retired"
    path.write_text(path.read_text(encoding="utf-8").replace("joe.md", f"{JOE}.md"))
    (root / "vault" / f"{JOE}.md").write_text("---\ndo_not_email: [\n---\n")


def _note_damaged(root: Path) -> None:
    edit(root / "vault" / "ada.md.retired", fold_undo=[{"into": JOE, "record": "joe.md"}])


def _bounced_since(root: Path) -> None:
    edit(root / "vault" / "joe.md", identifier_validity=[{**ENDED[0], "valid_until": "2021-01-01"}])


def _shared_bounced_since(root: Path) -> None:
    path = root / "vault" / "joe.md"
    more = {"identifier": SHARED, "valid_until": "2021-01-01"}
    edit(path, identifier_validity=[*fields(path)["identifier_validity"], more])


def _address_gone(root: Path) -> None:
    edit(root / "vault" / "joe.md", emails=[HIS, SHARED])


def _address_written_another_way(root: Path) -> None:
    edit(root / "vault" / "joe.md", emails=[HIS, HERS.title(), SHARED])


def _address_in_another_field(root: Path) -> None:
    edit(root / "vault" / "joe.md", former_emails=[HERS])


def _words_added_to_her_text(root: Path) -> None:
    path = root / "vault" / "joe.md"
    path.write_text(path.read_text(encoding="utf-8").rstrip() + " Not before noon.\n")


def _her_fields_cut(root: Path) -> None:
    edit(root / "vault" / "ada.md.retired", sections=None, role=None)


def _her_end_cut(root: Path) -> None:
    edit(root / "vault" / "ada.md.retired", identifier_validity=None)


def _her_text_cut(root: Path) -> None:
    path = root / "vault" / "ada.md.retired"
    path.write_text(path.read_text(encoding="utf-8").replace("By hand.", ""), encoding="utf-8")


CHANGES = [
    _no_note, _field_changed, _text_changed, _gone, _broken, _his_broken, _note_damaged,
    _bounced_since, _shared_bounced_since, _address_gone, _address_written_another_way,
    _address_in_another_field, _words_added_to_her_text, _her_fields_cut, _her_end_cut,
    _her_text_cut,
]  # fmt: skip


@pytest.mark.parametrize("change", CHANGES)
def test_when_it_cannot_tell_it_changes_no_record_and_names_them(
    root: Path, change: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    record(root, "ada.md", ADA, "By hand.\n", **ALL)
    record(root, "joe.md", JOE, "His.\n", emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    change(root)
    before = vault(root)
    for _ in range(2):  # the second time the page is live already
        capsys.readouterr()
        assert unfold(root, ADA) == 1
        read = capsys.readouterr()
        said = read.out + read.err
        assert is_live(root, ADA) and vault(root) == before
        assert "ada.md.retired" in said and "contact record" in said
        assert not any(value in said for value in (HERS, HIS, SHARED))


def _file_away(root: Path) -> None:
    (root / "vault" / "ada.md.retired").rename(root / "vault" / "old.bak")


def _folder_away(root: Path) -> None:
    (root / "vault").rename(root / "away")


@pytest.mark.parametrize(
    ("away", "named"), [(_file_away, "ada.md.retired"), (_folder_away, "folder")]
)
def test_a_folded_record_that_is_missing_is_said_each_time(
    root: Path, capsys: pytest.CaptureFixture[str], away: Any, named: str
) -> None:
    record(root, "ada.md", ADA, **ALL)
    record(root, "joe.md", JOE, emails=[HIS])
    before = {name: says(text) for name, text in vault(root).items()}
    merge(root, PAGES[ADA], PAGES[JOE])
    away(root)
    for _ in range(2):
        capsys.readouterr()
        assert unfold(root, ADA) == 1
        read = capsys.readouterr()
        assert named in read.out + read.err
    if away is _folder_away:
        shutil.rmtree(root / "vault", ignore_errors=True)
        (root / "away").rename(root / "vault")
    else:
        (root / "vault" / "old.bak").rename(root / "vault" / "ada.md.retired")
    assert unfold(root, ADA) == 0
    assert {name: says(text) for name, text in vault(root).items()} == before


def test_what_was_settled_by_hand_is_not_asked_about_again(root: Path) -> None:
    """The way the guide gives."""
    record(root, "ada.md", ADA, **ALL)
    record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    _bounced_since(root)
    assert unfold(root, ADA) == 1
    hers = (root / "vault" / "ada.md.retired").rename(root / "vault" / "ada.md")
    edit(hers, folded_into=None, retired_at=None, retired_reason=None, fold_undo=None)
    settled = vault(root)
    assert unfold(root, ADA) == 2 and vault(root) == settled


def _his_page_renamed(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (root / "wiki" / PAGES[JOE]).rename(root / "wiki" / f"{JOE}-joseph-brown.md")


def _his_page_deleted(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (root / "wiki" / PAGES[JOE]).unlink()


def _merged_on(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    merge(root, PAGES[ADA], PAGES[BOB])


@pytest.mark.parametrize("change", [_his_page_renamed, _his_page_deleted, _merged_on, _moved_whole])
def test_what_waits_is_found_whatever_became_of_the_pages(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: Any
) -> None:
    record(root, "ada.md", ADA, **ALL)
    record(root, "joe.md", JOE, emails=[HIS])
    before = {name: says(text) for name, text in vault(root).items()}
    merge(root, PAGES[ADA], PAGES[JOE])
    _field_changed(root)
    assert unfold(root, ADA) == 1
    edit(root / "vault" / "joe.md", role="chair")
    change(root, monkeypatch)
    capsys.readouterr()
    if change is _moved_whole:  # not a page of the wiki any more: it is named
        assert unfold(root, ADA) == 1 and "ada.md.retired" in capsys.readouterr().err
        return
    assert unfold(root, ADA) == 0
    assert {name: says(text) for name, text in vault(root).items()} == before


def test_a_record_left_by_an_older_version_is_named(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """It undid the pages only, and then the two were merged and undone again."""
    record(root, "ada.md", ADA, **ALL)
    record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    _no_note(root)
    unfold(root, ADA)
    merge(root, PAGES[ADA], PAGES[JOE])
    capsys.readouterr()
    assert unfold(root, ADA) == 1
    assert "ada.md.retired" in capsys.readouterr().err


def test_after_what_was_in_the_way_is_settled_it_goes_on(root: Path) -> None:
    record(root, "ada.md", ADA, **ALL)
    record(root, "joe.md", JOE, emails=[HIS])
    before = {name: says(text) for name, text in vault(root).items()}
    merge(root, PAGES[ADA], PAGES[JOE])
    _field_changed(root)
    assert unfold(root, ADA) == 1
    edit(root / "vault" / "joe.md", role="chair")
    assert unfold(root, ADA, "--json") == 0 and vault(root).keys() != before.keys()  # dry run
    assert unfold(root, ADA) == 0
    assert {name: says(text) for name, text in vault(root).items()} == before
    assert unfold(root, ADA) == 2  # nothing is left


def test_a_page_in_a_private_place_leaves_the_records_and_names_them(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    record(root, "ada.md", ADA, **ALL)
    record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    _moved_whole(root, monkeypatch)
    before = vault(root)
    capsys.readouterr()
    assert unfold(root, ADA) == 1
    assert "ada.md.retired" in capsys.readouterr().err and vault(root) == before


def test_a_page_that_only_got_a_question_leaves_the_records(root: Path) -> None:
    record(root, "ada.md", ADA, **ALL)
    record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    his = root / "wiki" / PAGES[JOE]
    his.write_text(his.read_text(encoding="utf-8") + "\nMore.\n", encoding="utf-8")
    before = vault(root)
    assert unfold(root, ADA) == 1
    assert vault(root) == before


# --- two folds into one person ---


@pytest.mark.parametrize("shared", [
    {"emails": [SHARED]},
    {"do_not_email": MARK},
    {"role": "chair"},
    {"identifier_validity": [{"identifier": HIS, "valid_until": "2020-01-01"}], "emails": [HIS]},
], ids=["address", "mark", "field", "end"])  # fmt: skip
def test_what_a_person_who_is_still_folded_says_too_is_not_taken_off(
    root: Path, shared: dict[str, Any]
) -> None:
    """Two pages of one merge, and only the first is taken back: that person waits."""
    record(root, "ada.md", ADA, **{**shared, "emails": [HERS, *shared.get("emails", [])]})
    record(root, "bob.md", BOB, **{**shared, "emails": [BOBS, *shared.get("emails", [])]})
    record(root, "joe.md", JOE, emails=[HIS])
    before = {name: says(text) for name, text in vault(root).items()}
    merge(root, PAGES[ADA], PAGES[JOE])
    merge(root, PAGES[BOB], PAGES[JOE])
    folded = vault(root)
    first = undo_contact_folds(root / "vault", ADA, apply=True)
    assert first.left and "bob.md.retired" in first.left and vault(root) == folded
    for uid in (BOB, ADA):
        done = undo_contact_folds(root / "vault", uid, apply=True)
        assert done.restored and not done.left
    assert {name: says(text) for name, text in vault(root).items()} == before


@pytest.mark.parametrize("first", [ADA, BOB])
def test_only_the_records_of_the_one_taken_back_return(root: Path, first: str) -> None:
    record(root, "ada.md", ADA, emails=[HERS], do_not_email=MARK)
    record(root, "bob.md", BOB, "Bobs.\n", emails=[BOBS])
    his = record(root, "joe.md", JOE, "His.\n", emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    merge(root, PAGES[BOB], PAGES[JOE])
    assert undo_contact_folds(root / "vault", first, apply=True).restored
    left = fields(his)
    assert set(left["emails"]) == {HIS, BOBS if first == ADA else HERS}
    assert ("do_not_email" in left) is (first == BOB)
    assert ("Bobs." in his.read_text(encoding="utf-8")) is (first == ADA)


@pytest.mark.parametrize("facts", [False, True])
@pytest.mark.parametrize("first", [ADA, BOB])
def test_two_pages_of_one_merge_do_not_wait_for_each_other(
    root: Path, first: str, facts: bool
) -> None:
    """Both have the same fields, with something else in them. With a fact about one address,
    the one who was folded in first waits for the other."""
    from athenaeum.merge_resolution import resolve_merge
    from athenaeum.pending_merges import parse_pending_merges

    def more(tag: str, usage: str) -> dict[str, Any]:
        uses = [{"identifier": SHARED, "usage_class": usage}]
        also = {"contact_classification": uses} if facts else {}
        return {"tags": [tag], "sections": {"notes": {tag: tag}}, **also}

    record(root, "ada.md", ADA, "Hers.\n", emails=[HERS], **more("b", "observed"))
    record(root, "bob.md", BOB, "Bobs.\n", emails=[BOBS], **more("c", "provider"))
    record(root, "joe.md", JOE, emails=[HIS, SHARED])
    before = {name: says(text) for name, text in vault(root).items()}
    fold = ["--into", PAGES[JOE], "--rationale", "one person", "--apply", "--path", str(root)]
    both = ["--source", PAGES[ADA], "--source", PAGES[BOB]]
    assert main(["decisions", "propose-fold", *fold, *both]) == 0
    queue = root / "wiki" / "_pending_merges.md"
    with opened(root) as store:
        (waits,) = [m for m in parse_pending_merges(queue) if not m.resolved]
        assert resolve_merge(queue, waits.id, "approve", store=store)["ok"]
    waits = facts and first == ADA
    assert unfold(root, first) == (1 if waits else 0)
    assert unfold(root, BOB if first == ADA else ADA) == 0
    if waits:
        assert unfold(root, first) == 0
    assert {name: says(text) for name, text in vault(root).items()} == before


@pytest.mark.parametrize("same_second", [False, True])
@pytest.mark.parametrize("joe_has_it", [False, True])
def test_two_ends_of_one_address_go_back_to_their_own(
    root: Path, monkeypatch: pytest.MonkeyPatch, same_second: bool, joe_has_it: bool
) -> None:
    from athenaeum import contact_record_fold

    if same_second:
        for module in (contact_record_fold, pii):
            monkeypatch.setattr(module, "now_iso", lambda *_: "2027-01-01T00:00:00Z")
    for name, uid, mail, end in (
        ("ada.md", ADA, HERS, "2090-01-01"),
        ("bob.md", BOB, BOBS, "2012-01-01"),
    ):
        ends = [{"identifier": SHARED, "valid_until": end}]
        record(root, name, uid, emails=[mail, SHARED], identifier_validity=ends)
    record(root, "joe.md", JOE, emails=[HIS, SHARED] if joe_has_it else [HIS])
    before = {name: says(text) for name, text in vault(root).items()}
    merge(root, PAGES[ADA], PAGES[JOE])
    merge(root, PAGES[BOB], PAGES[JOE])
    done = [undo_contact_folds(root / "vault", uid, apply=True) for uid in (ADA, BOB, ADA)]
    assert done[0].left and not done[0].restored
    assert done[1].restored and done[2].restored and not done[1].left + done[2].left
    assert {name: says(text) for name, text in vault(root).items()} == before


# --- a stop at each write ---


class Stopped(BaseException):
    pass


def test_a_failure_on_the_way_is_not_told_as_nothing_changed(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record(root, "ada.md", ADA, **ALL)
    record(root, "joe.md", JOE, emails=[HIS])
    before = {name: says(text) for name, text in vault(root).items()}
    merge(root, PAGES[ADA], PAGES[JOE])
    with pytest.MonkeyPatch.context() as patch:
        stop_at(patch, root, 2, ConflictError("changed"))  # his record, after hers is live
        capsys.readouterr()
        assert unfold(root, ADA) == 1
    said = capsys.readouterr().err
    assert "only in part" in said and "ada.md" in said and "no contact record was" not in said
    marked_and_kept(root)
    assert unfold(root, ADA) == 0
    assert {name: says(text) for name, text in vault(root).items()} == before


def is_record(name: str) -> bool:
    return ".md" in name and "/" not in name  # a parked suspect is in a folder


def stop_at(
    monkeypatch: pytest.MonkeyPatch, root: Path, number: int, how: BaseException | None = None
) -> dict[str, int]:
    """Stop before the *number*-th change of a contact record."""
    count = {"n": 0}
    probe = DirView(root / "vault")
    for faces in {type(probe.pages), type(probe.files)}:
        for name in ("put", "move", "delete"):
            real = getattr(faces, name, None)
            if real is None:
                continue

            def door(self: Any, *args: Any, _real: Any = real, **kwargs: Any) -> Any:
                if Path(self._view.root).name == "vault" and is_record(args[0]):
                    count["n"] += 1
                    if count["n"] == number:
                        raise how or Stopped
                return _real(self, *args, **kwargs)

            monkeypatch.setattr(faces, name, door)
    return count


def marked_and_kept(root: Path) -> None:
    """Each value is in a file, and a live record has the mark."""
    texts = vault(root)
    assert all(any(value in text for text in texts.values()) for value in (HERS, HIS, SHARED))
    live = [parse_frontmatter(text)[0] for name, text in texts.items() if name.endswith(".md")]
    assert any(pii.do_not_email_state(meta).marked for meta in live)


@pytest.mark.parametrize("number", range(1, 7))
@pytest.mark.parametrize("fresh", [False, True], ids=["onto-a-record", "onto-a-new-one"])
def test_a_stop_in_the_undo_is_finished_by_running_again(
    root: Path, number: int, fresh: bool
) -> None:
    record(root, "ada.md", ADA, "By hand.\n", **ALL)
    if not fresh:
        record(root, "joe.md", JOE, "His.\n", emails=[HIS])
    else:
        record(root, "bob.md", BOB, "His.\n", emails=[HIS])
    before = {name: says(text) for name, text in vault(root).items()}
    merge(root, PAGES[ADA], PAGES[JOE])
    with pytest.MonkeyPatch.context() as patch:
        stop_at(patch, root, number)
        try:
            assert unfold(root, ADA) == 0
            stopped = False
        except Stopped:
            stopped = True
    assert stopped is (number <= (5 if fresh else 3))  # every change was stopped at once
    marked_and_kept(root)
    assert unfold(root, ADA) in (0, 2)
    after = {name: says(text) for name, text in vault(root).items() if name.endswith(".md")}
    after.pop(f"{JOE}.md", None)  # made for the fold, and empty when the stop was before the end
    assert after == before


@pytest.mark.parametrize("number", range(1, 6))
def test_a_stop_in_the_fold_can_be_undone(root: Path, number: int) -> None:
    record(root, "ada.md", ADA, "By hand.\n", **ALL)
    record(root, "joe.md", JOE, "His.\n", emails=[HIS])
    before = {name: says(text) for name, text in vault(root).items()}
    with pytest.MonkeyPatch.context() as patch:
        stop_at(patch, root, number)
        try:
            merge(root, PAGES[ADA], PAGES[JOE])
            stopped = False
        except Stopped:
            stopped = True
    assert stopped is (number <= 4)
    marked_and_kept(root)
    repair(root)  # it finishes the fold
    assert [name for name in vault(root) if name.endswith(".md")] == ["joe.md"]
    assert unfold(root, ADA) == 0
    assert {name: says(text) for name, text in vault(root).items()} == before


def test_a_fold_that_ran_again_on_a_changed_record_is_not_guessed_about(root: Path) -> None:
    record(root, "ada.md", ADA, "By hand.\n", **ALL)
    his = record(root, "joe.md", JOE, "His.\n", emails=[HIS])
    with pytest.MonkeyPatch.context() as patch:
        stop_at(patch, root, 2)  # the note is written and his record is not
        with pytest.raises(Stopped):
            merge(root, PAGES[ADA], PAGES[JOE])
    assert "fold_undo" in fields(root / "vault" / "ada.md")
    edit(his, emails=[HIS, HERS])  # his own now, and the note says that the fold added it
    repair(root)
    before = vault(root)
    assert unfold(root, ADA) == 1
    assert vault(root) == before


# --- the other commands ---


@pytest.mark.parametrize("undone", [True, False])
def test_repair_folds_nothing_for_a_merge_that_was_undone(root: Path, undone: bool) -> None:
    his = record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    if undone:
        assert unfold(root, ADA) == 0
    record(root, "ada.md", ADA, emails=[HERS])
    (root / "wiki" / PAGES[ADA]).unlink()
    repair(root)
    assert (HERS in his.read_text(encoding="utf-8")) is not undone
    assert (root / "vault" / "ada.md").exists() is undone


def test_repair_folds_for_a_merge_that_was_approved_again(root: Path) -> None:
    his = record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    assert unfold(root, ADA) == 0
    merge(root, PAGES[ADA], PAGES[JOE])
    record(root, "ada.md", ADA, emails=[HERS])
    (root / "wiki" / PAGES[ADA]).unlink()
    repair(root)
    assert HERS in his.read_text(encoding="utf-8")


def test_the_unfold_is_no_executed_merge(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    merge(root, PAGES[ADA], PAGES[JOE])
    assert unfold(root, ADA) == 0
    capsys.readouterr()
    assert main(["decisions", "provenance", "--json", "--path", str(root)]) == 0
    assert [r["write_kind"] for r in json.loads(capsys.readouterr().out)] == ["fold-into-existing"]


def test_no_note_is_shown_or_carried(root: Path) -> None:
    record(root, "ada.md", ADA, **ALL)
    his = record(root, "joe.md", JOE, emails=[HIS])
    merge(root, PAGES[ADA], PAGES[JOE])
    merge(root, PAGES[JOE], PAGES[BOB])
    bobs = root / "vault" / f"{BOB}.md"
    assert not his.exists() and "fold_undo" not in bobs.read_text(encoding="utf-8")
    ledger = (root / "vault" / "_contact_record_retirements.jsonl").read_text(encoding="utf-8")
    ledger += (root / "wiki" / "_merge_provenance.jsonl").read_text(encoding="utf-8")
    assert not re.search(r"home\.example\.com|ada\.md.*unfold", ledger)
    assert unfold(root, JOE) == 0
    now = hashlib.sha256(his.read_bytes()).hexdigest()
    assert unfold(root, ADA) == 0
    texts = [now, *(hashlib.sha256(t.encode("utf-8")).hexdigest() for t in vault(root).values())]
    rows = (root / "vault" / "_contact_record_retirements.jsonl").read_text(encoding="utf-8")
    undone = [row for row in rows.splitlines() if '"op":"undo"' in row]
    assert undone and not any(sha in row for sha in texts for row in undone)
    assert fields(root / "vault" / "ada.md") == {"uid": ADA, "pii": True, **ALL}
    with opened(root) as store:
        report = check_marks(store, load_config(root))
        assert not report.lost and not report.unjudged
