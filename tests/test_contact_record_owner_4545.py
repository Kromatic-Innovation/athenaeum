# SPDX-License-Identifier: Apache-2.0
"""A contact record is only ever the one of the person its ``uid`` names (athenaeum#4545).

Every person, organisation and address here is invented."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum import doctor, pii
from athenaeum.cli import main
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.pii_attribution import build_attribution_context
from athenaeum.storage import load_config
from tests.privacy_support import MAPPED, PERSON_PAGE, PERSON_UID, opened, page, seed, text_of

JOE, JOE_PAGE = "aaaa0003", "aaaa0003-joe-brown.md"
VALUE = "joe.brown@home.example.com"
LATER = "joe@new.example.com"
#: Gives the same file name as :data:`VALUE`.
SAME_NAME = "joe-brown@home.example.com"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    pages = {
        PERSON_PAGE: page(PERSON_UID, "person", "Ada Quill"),
        JOE_PAGE: page(JOE, "person", "Joe Brown"),
    }
    return seed(tmp_path / "k", MAPPED, pages=pages)


def file_for(
    store: Any, root: Path, uid: str, name: str, value: str = VALUE, field: str = "emails"
) -> pii.ObservedContactWrite:
    place = build_attribution_context(store, load_config(root)).contacts_place
    return pii.record_contact_value(
        place,
        value,
        uid=uid,
        name=name,
        usage_class=pii.USAGE_CLASS_UNCLASSIFIED,
        field=field,
        source="a note",
        observed_at="2024-01-01T00:00:00Z",
    )


def records(root: Path) -> dict[str, list[str]]:
    """``uid: its addresses``, of every contact record."""
    found: dict[str, list[str]] = {}
    for path in sorted((root / "vault").glob("*.md")):
        meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
        listed = [value for field in pii.CONTACT_IDENTIFIER_FIELDS for value in meta.get(field, [])]
        found.setdefault(str(meta.get("uid")), []).extend(listed)
    return found


def joe_has_another_address_now(store: Any, root: Path) -> Path:
    """His contact record was made for :data:`VALUE` and keeps that file name."""
    path = file_for(store, root, JOE, "Joe Brown").path
    assert path is not None
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace(VALUE, LATER), encoding="utf-8")
    return path


# --- a file name is no owner ---


@pytest.mark.parametrize("field", ["emails", "alt_emails"])
def test_an_address_that_was_replaced_is_filed_on_a_record_of_its_own(
    root: Path, field: str
) -> None:
    with opened(root) as store:
        joes = joe_has_another_address_now(store, root)
        before = joes.read_bytes()
        done = file_for(store, root, PERSON_UID, "Ada Quill", field=field)
        assert file_for(store, root, PERSON_UID, "Ada Quill", field=field).path == done.path
    assert joes.read_bytes() == before
    assert records(root) == {JOE: [LATER], PERSON_UID: [VALUE]}


def test_two_people_whose_addresses_give_one_file_name(root: Path) -> None:
    with opened(root) as store:
        first = file_for(store, root, JOE, "Joe Brown").path
        second = file_for(store, root, PERSON_UID, "Ada Quill", SAME_NAME).path
        third = file_for(store, root, "aaaa0009", "Kit", "joe_brown@home.example.com").path
    assert first is not None and second is not None and third is not None
    assert [first.name, second.name, third.name] == [
        "contact-joe-brown-home-example-com.md",
        "contact-joe-brown-home-example-com-2.md",
        "contact-joe-brown-home-example-com-3.md",
    ]
    assert records(root)[JOE] == [VALUE] and records(root)[PERSON_UID] == [SAME_NAME]


def test_a_file_named_after_a_uid_that_is_somebody_elses(root: Path) -> None:
    (root / "vault").mkdir(exist_ok=True)
    taken = root / "vault" / f"{PERSON_UID}.md"
    text = render_frontmatter({"uid": JOE, "pii": True, "emails": [LATER]}) + "\n"
    taken.write_text(text, encoding="utf-8")
    with opened(root) as store:
        file_for(store, root, PERSON_UID, "Ada Quill", "+1 415 555 0134", "phones")
        path, meta, _ = pii.read_surface_record(root / "vault", PERSON_UID)
        assert meta["uid"] == PERSON_UID and path != taken
        other, nothing, _ = pii.read_surface_record(root / "vault", "aaaa0009")
        assert nothing == {} and other.name == "aaaa0009.md"
    assert taken.read_text(encoding="utf-8") == text


def test_a_correction_does_not_replace_the_record_of_somebody_else(root: Path) -> None:
    (root / "vault").mkdir(exist_ok=True)
    taken = root / "vault" / f"{PERSON_UID}.md"
    text = render_frontmatter({"uid": JOE, "pii": True, "emails": [LATER]}) + "\n"
    taken.write_text(text, encoding="utf-8")
    path, meta, _ = pii.read_surface_record(root / "vault", PERSON_UID)
    assert meta == {} and path.name == f"{PERSON_UID}-2.md"


def test_a_bounce_is_not_marked_on_the_record_of_somebody_else(root: Path) -> None:
    with opened(root) as store:
        joes = joe_has_another_address_now(store, root)
        before = joes.read_bytes()
        place = build_attribution_context(store, load_config(root)).contacts_place
        mark = {"diagnostic": "550", "observed_at": "2024-01-02", "source": "a note"}
        marked, _ = pii.mark_bounced(place, VALUE, **mark)
        again, changed = pii.mark_bounced(place, VALUE, **mark)
        assert (again, changed) == (marked, False) and joes.read_bytes() == before
        # The mark names nobody, so the address can still be filed for a person there.
        assert file_for(store, root, PERSON_UID, "Ada Quill").path == marked


def test_a_bounce_finds_a_record_that_was_made_after_the_index(root: Path) -> None:
    with opened(root) as store:
        place = build_attribution_context(store, load_config(root)).contacts_place
        index = pii.ExcludedRecordIndex(place.root)
        assert index.uids() == []
        joes = file_for(store, root, JOE, "Joe Brown").path
        marked, _ = pii.mark_bounced(
            place, VALUE, diagnostic="550", observed_at="2024-01-02", source="a note", index=index
        )
    assert marked == joes and records(root) == {JOE: [VALUE]}


def test_a_fold_makes_a_record_of_its_own_when_the_name_is_taken(root: Path) -> None:
    from athenaeum.contact_record_fold import fold_absorbed_contact_records

    with opened(root) as store:
        file_for(store, root, JOE, "Joe Brown")
        taken = root / "vault" / f"{PERSON_UID}.md"
        text = render_frontmatter({"uid": "aaaa0009", "pii": True, "emails": [LATER]}) + "\n"
        taken.write_text(text, encoding="utf-8")
        place = build_attribution_context(store, load_config(root)).contacts_place
        fold_absorbed_contact_records(place, [(JOE, PERSON_UID)])
    assert taken.read_text(encoding="utf-8") == text
    assert records(root) == {"aaaa0009": [LATER], PERSON_UID: [VALUE]}


@pytest.mark.parametrize("whose", [JOE, PERSON_UID], ids=["somebody-elses", "her-own"])
def test_migrate_pii_goes_by_the_uid_and_not_the_page_name(root: Path, whose: str) -> None:
    """A record of the page's name with another uid can be from before the page got a new uid,
    so the command refuses and the owner looks."""
    (root / "vault").mkdir(exist_ok=True)
    there = root / "vault" / PERSON_PAGE
    text = render_frontmatter({"uid": whose, "pii": True, "emails": [LATER]}) + "\n"
    there.write_text(text, encoding="utf-8")
    path = root / "wiki" / PERSON_PAGE
    path.write_text(
        page(PERSON_UID, "person", "Ada Quill", "Write to ada@home.example.com."), "utf-8"
    )
    argv = ["storage", "migrate-pii", "--path", str(root), "--page", str(path), "--apply"]
    assert (main(argv) == 0) is (whose == PERSON_UID)
    mine = {PERSON_UID: [LATER, "ada@home.example.com"], JOE: [LATER]}
    assert records(root) == {whose: mine[whose]}
    assert ("ada@home" in text_of(root, PERSON_PAGE)) is (whose == JOE)


def _named_by_address(root: Path) -> list[str]:
    name = "aaaa0005-jane-doe-at-acme.md"
    text = page("aaaa0005", "person", "jane.doe@acme.example.com").partition("# ")[0]
    (root / "wiki" / name).write_text(text, encoding="utf-8")
    return ["storage", "migrate-pii", "--path", str(root), "--all", "--rename-only", "--apply"]


@pytest.mark.parametrize("whose", ["aaaa0006", "aaaa0005"], ids=["somebody-elses", "her-own"])
def test_a_rename_goes_by_the_uid_and_not_the_new_name(root: Path, whose: str) -> None:
    (root / "vault").mkdir(exist_ok=True)
    there = root / "vault" / "jane-doe.md"
    text = render_frontmatter({"uid": whose, "pii": True, "emails": [LATER]}) + "\n"
    there.write_text(text, encoding="utf-8")
    assert main(_named_by_address(root)) == 0
    mine = [LATER] if whose == "aaaa0005" else []
    assert records(root)["aaaa0005"] == [*mine, "jane.doe@acme.example.com"]
    assert (there.read_text(encoding="utf-8") == text) is (whose == "aaaa0006")


def test_a_rename_does_not_replace_the_page_of_somebody_of_that_name(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = root / "wiki" / "jane-doe.md"
    other.write_text(page("aaaa0006", "person", "Jane Doe", "Another person."), encoding="utf-8")
    before = other.read_bytes()
    assert main([*_named_by_address(root), "--list-deferred"]) == 0
    assert other.read_bytes() == before
    assert "jane.doe@acme.example.com" in text_of(root, "aaaa0005-jane-doe-at-acme.md")
    assert "there is a page jane-doe.md already" in capsys.readouterr().out


# --- two processes ---


def in_a_process(go: str, root: str, uid: str, name: str, *values: str) -> None:
    with opened(Path(root)) as store:
        print("ready", flush=True)
        while not Path(go).exists():
            time.sleep(0.001)
        print(*(file_for(store, Path(root), uid, name, value).outcome for value in values))


def _together(tmp_path: Path, *args: tuple[str, ...]) -> list[str]:
    go = tmp_path / "go"
    code = f"import sys; from {__name__} import in_a_process as f; f(*sys.argv[1:])"
    running = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(go), *each],
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE,
            text=True,
        )
        for each in args
    ]
    for one in running:
        assert one.stdout is not None and one.stdout.readline() == "ready\n"
    go.touch()
    said = [one.communicate()[0].strip() for one in running]
    assert [one.returncode for one in running] == [0] * len(running)
    return said


def test_two_processes_that_need_one_file_name(root: Path, tmp_path: Path) -> None:
    with opened(root) as store:
        build_attribution_context(store, load_config(root))  # makes the key
    ends = [f"home{n}.example.com" for n in range(8)]
    joes, adas = [f"joe.brown@{end}" for end in ends], [f"joe-brown@{end}" for end in ends]
    said = _together(
        tmp_path, (str(root), JOE, "Joe", *joes), (str(root), PERSON_UID, "Ada", *adas)
    )
    assert said == [" ".join(["minted"] * 8)] * 2
    found = records(root)
    assert (sorted(found[JOE]), sorted(found[PERSON_UID])) == (joes, adas)
    assert len(found) == 2


def test_two_processes_that_file_the_same_addresses_for_two_people(
    root: Path, tmp_path: Path
) -> None:
    """The first one has it; the other is told that it is somebody else's."""
    with opened(root) as store:
        build_attribution_context(store, load_config(root))
    values = [f"joe.brown@home{n}.example.com" for n in range(12)]
    both = ((str(root), JOE, "Joe", *values), (str(root), PERSON_UID, "Ada", *values))
    said = [each.split() for each in _together(tmp_path, *both)]
    assert [sorted(pair) for pair in zip(*said, strict=True)] == [["minted", "other-entity"]] * 12
    assert sorted(value for each in records(root).values() for value in each) == sorted(values)


def _filed_just_before(
    store: Any, root: Path, monkeypatch: pytest.MonkeyPatch, value: str = VALUE
) -> None:
    """Another process files *value* for Joe after it was looked up and before a name is
    chosen."""
    choose = pii.free_record_path

    def first(*args: Any, **kwargs: Any) -> Path:
        monkeypatch.setattr(pii, "free_record_path", choose)
        file_for(store, root, JOE, "Joe Brown", value)
        return choose(*args, **kwargs)

    monkeypatch.setattr(pii, "free_record_path", first)


def test_an_address_filed_in_between_is_not_filed_for_a_second_person(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with opened(root) as store:
        _filed_just_before(store, root, monkeypatch)
        done = file_for(store, root, PERSON_UID, "Ada Quill")
    assert (done.outcome, records(root)) == ("other-entity", {JOE: [VALUE]})


def test_a_bounce_goes_on_the_record_that_was_made_in_between(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with opened(root) as store:
        _filed_just_before(store, root, monkeypatch)
        place = build_attribution_context(store, load_config(root)).contacts_place
        path, _ = pii.mark_bounced(place, VALUE, diagnostic="550", observed_at="x", source="n")
        assert pii.uid_on_record(path) == JOE
    assert len(list((root / "vault").glob("*.md"))) == 1


# --- a record whose fields cannot be read, or that names nobody ---

UNREADABLE = {
    "yaml": f"---\nuid: {JOE}\nname: [Joe\n---\n\nKeep this.\n",
    "text": "Keep this.\n",
    "no-end": f"---\nuid: {JOE}\n\nKeep this.\n",
}


@pytest.mark.parametrize("text", UNREADABLE.values(), ids=UNREADABLE)
def test_a_record_that_cannot_be_read_as_fields_is_left_alone(root: Path, text: str) -> None:
    from athenaeum.contact_record_fold import fold_absorbed_contact_records

    (root / "vault").mkdir(exist_ok=True)
    named = pii.default_bounce_record_path(root / "vault", VALUE)
    own = root / "vault" / f"{PERSON_UID}.md"
    for path in (named, own):
        path.write_text(text, encoding="utf-8")
    with opened(root) as store:
        place = build_attribution_context(store, load_config(root)).contacts_place
        mark = {"diagnostic": "550", "observed_at": "2024-01-02", "source": "a note"}
        pii.mark_bounced(place, SAME_NAME, **mark)
        file_for(store, root, JOE, "Joe Brown")
        path, meta, body = pii.read_surface_record(root / "vault", PERSON_UID)
        assert (path.name, meta, body) == (f"{PERSON_UID}-2.md", {}, "")
        fold_absorbed_contact_records(place, [(JOE, PERSON_UID)])
    assert {named.read_text(encoding="utf-8"), own.read_text(encoding="utf-8")} == {text}
    assert records(root)[PERSON_UID] == [VALUE]


@pytest.mark.parametrize("before", ["", "\ufeff", "\n"], ids=["plain", "mark", "blank"])
def test_a_record_is_read_whatever_invisible_stands_before_its_fields(
    root: Path, before: str
) -> None:
    from athenaeum.contact_record_fold import fold_absorbed_contact_records

    (root / "vault").mkdir(exist_ok=True)
    named = pii.default_bounce_record_path(root / "vault", VALUE)
    named.write_text(f"{before}---\nuid: {JOE}\n---\n", encoding="utf-8")
    with opened(root) as store:
        place = build_attribution_context(store, load_config(root)).contacts_place
        mark = {"diagnostic": "550", "observed_at": "2024-01-02", "source": "a note"}
        pii.mark_bounced(place, SAME_NAME, **mark)
        assert pii.read_surface_record(root / "vault", JOE)[1]["uid"] == JOE
        fold_absorbed_contact_records(place, [(JOE, PERSON_UID)])
    assert not named.exists() and JOE not in records(root)


@pytest.mark.parametrize("field", ["phones", "alt_emails"])
def test_a_file_named_after_the_person_that_has_no_uid_is_theirs(root: Path, field: str) -> None:
    (root / "vault").mkdir(exist_ok=True)
    own = root / "vault" / f"{PERSON_UID}.md"
    text = render_frontmatter({"pii": True, "emails": [LATER], "note": "keep"}) + "\nKeep this.\n"
    own.write_text(text, encoding="utf-8")
    path, meta, body = pii.read_surface_record(root / "vault", PERSON_UID)
    assert path == own and meta["note"] == "keep" and "Keep this." in body
    value = "+1 415 555 0134" if field == "phones" else VALUE
    with opened(root) as store:
        done = file_for(store, root, PERSON_UID, "Ada Quill", value, field)
    assert (done.outcome, done.path) == ("minted", own)
    meta, body = parse_frontmatter(own.read_text(encoding="utf-8"))
    assert meta[field] == [value] and meta["emails"] == [LATER] and "Keep this." in body


def test_a_rename_that_was_stopped_before_the_old_page_went_is_finished(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import storage_migrate

    argv = _named_by_address(root)

    def end(*_: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(storage_migrate, "erase_file", end)
        with pytest.raises(KeyboardInterrupt):
            main(argv)
    assert (root / "wiki" / "jane-doe.md").exists()
    assert main(argv) == 0
    assert not (root / "wiki" / "aaaa0005-jane-doe-at-acme.md").exists()
    assert records(root) == {"aaaa0005": ["jane.doe@acme.example.com"]}


def _stopped(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], Path, Path]:
    """A rename that was killed when the new page stood and the old one was not removed."""
    from athenaeum import storage_migrate

    argv = _named_by_address(root)

    def end(*_: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(storage_migrate, "erase_file", end)
        with pytest.raises(KeyboardInterrupt):
            main(argv)
    return argv, root / "wiki" / "aaaa0005-jane-doe-at-acme.md", root / "wiki" / "jane-doe.md"


@pytest.mark.parametrize("changed", ["old", "new"])
def test_a_stopped_rename_leaves_both_pages_when_one_was_changed(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], changed: str
) -> None:
    argv, old, new = _stopped(root, monkeypatch)
    page_changed = old if changed == "old" else new
    page_changed.write_text(page_changed.read_text("utf-8") + "\nAdded later.\n", "utf-8")
    before = old.read_bytes(), new.read_bytes()
    capsys.readouterr()
    assert main([*argv, "--list-deferred"]) == 1
    assert (old.read_bytes(), new.read_bytes()) == before
    assert f"{old.name}\tjane-doe.md has the same uid and other text" in capsys.readouterr().out
    assert main(["storage", "migrate-pii", "--path", str(root), "--page", str(old),
                 "--rename-only", "--apply"]) == 1  # fmt: skip
    assert (old.read_bytes(), new.read_bytes()) == before


def test_a_date_on_the_new_page_does_not_keep_a_stopped_rename_open(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv, old, new = _stopped(root, monkeypatch)
    text = new.read_text("utf-8").replace("type:", "updated: '2024-05-06'\ntype:")
    new.write_text(text, "utf-8")
    assert main(argv) == 0
    assert not old.exists() and new.read_text("utf-8") == text


def test_two_pages_of_one_uid_are_both_left(root: Path) -> None:
    argv = _named_by_address(root)
    old, new = root / "wiki" / "aaaa0005-jane-doe-at-acme.md", root / "wiki" / "jane-doe.md"
    new.write_text(page("aaaa0005", "person", "Jane Doe", "Another page."), encoding="utf-8")
    before = old.read_bytes(), new.read_bytes()
    assert main(argv) == 1
    assert (old.read_bytes(), new.read_bytes()) == before


@pytest.mark.parametrize("more", [[], ["--rename-only"]], ids=["values", "rename"])
@pytest.mark.parametrize("target", ["--page", "--all"])
def test_a_page_that_is_not_text_is_named_and_the_command_fails(
    root: Path, capsys: pytest.CaptureFixture[str], target: str, more: list[str]
) -> None:
    bad = root / "wiki" / "bad.md"
    bad.write_bytes(b"\xff\xfe\x00")
    aim = [target, str(bad)] if target == "--page" else [target]
    assert main(["storage", "migrate-pii", "--path", str(root), *aim, *more, "--apply"]) == 1
    assert "bad.md" in capsys.readouterr().err


def test_a_rename_to_another_spelling_of_the_same_file_name_keeps_the_page(root: Path) -> None:
    """On a volume that folds case, `jane-doe.md` is the file `Jane-Doe.md`."""
    text = page("aaaa0005", "person", "jane.doe@acme.example.com", "Keep this.")
    old, new = root / "wiki" / "Jane-Doe.md", root / "wiki" / "jane-doe.md"
    old.write_text(text, encoding="utf-8")
    if not new.exists():  # a volume that does not: the same file by a second link
        os.link(old, new)
    argv = ["storage", "migrate-pii", "--path", str(root), "--all", "--rename-only", "--apply"]
    assert main(argv) == 0
    meta, body = parse_frontmatter(old.read_text(encoding="utf-8"))
    assert (meta["name"], meta["uid"]) == ("Jane Doe", "aaaa0005") and "Keep this." in body
    assert records(root) == {"aaaa0005": ["jane.doe@acme.example.com"]}


def test_a_new_name_with_reslug_keeps_a_page_whose_file_name_differs_in_case(root: Path) -> None:
    text = page("aaaa0005", "person", "J. Doe", "Keep this.")
    path = root / "wiki" / "Jane-Doe.md"
    path.write_text(text, encoding="utf-8")
    argv = ["entity", "rename", "--uid", "aaaa0005", "--name", "Jane Doe", "--reslug", "--apply"]
    assert main([*argv, "--path", str(root)]) == 0
    assert "Keep this." in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("text", UNREADABLE.values(), ids=UNREADABLE)
def test_migrate_pii_refuses_when_the_record_cannot_be_read(
    root: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    (root / "vault").mkdir(exist_ok=True)
    there = root / "vault" / PERSON_PAGE
    there.write_text(text, encoding="utf-8")
    path = root / "wiki" / PERSON_PAGE
    before = page(PERSON_UID, "person", "Ada Quill", "Write to ada@home.example.com.")
    path.write_text(before, "utf-8")
    argv = ["storage", "migrate-pii", "--path", str(root), "--page", str(path), "--apply"]
    assert main(argv) != 0
    assert "cannot be read" in capsys.readouterr().err
    assert (there.read_text("utf-8"), path.read_text("utf-8")) == (text, before)
    assert main(["storage", "migrate-pii", "--path", str(root), "--all", "--apply"]) == 1
    said = capsys.readouterr().out
    assert "cannot be read; repair it" in said and "disagrees" not in said
    assert (there.read_text("utf-8"), path.read_text("utf-8")) == (text, before)


def test_migrate_pii_keeps_the_text_of_a_record_it_adds_to(root: Path) -> None:
    (root / "vault").mkdir(exist_ok=True)
    there = root / "vault" / PERSON_PAGE
    fields = render_frontmatter({"uid": PERSON_UID, "pii": True, "emails": [LATER]})
    there.write_text(fields + "\nKeep this.\n", encoding="utf-8")
    path = root / "wiki" / PERSON_PAGE
    text = page(PERSON_UID, "person", "Ada Quill", "Write to ada@home.example.com.")
    path.write_text(text, "utf-8")
    argv = ["storage", "migrate-pii", "--path", str(root), "--page", str(path), "--apply"]
    assert main(argv) == 0
    assert "Keep this." in there.read_text("utf-8")
    assert records(root) == {PERSON_UID: [LATER, "ada@home.example.com"]}


@pytest.mark.parametrize("more", [[], [VALUE]], ids=["nothing-new", "an-address"])
def test_a_fold_onto_a_file_named_after_the_person_writes_the_uid(
    root: Path, more: list[str]
) -> None:
    from athenaeum.contact_record_fold import fold_absorbed_contact_records

    (root / "vault").mkdir(exist_ok=True)
    own = root / "vault" / f"{PERSON_UID}.md"
    own.write_text(render_frontmatter({"pii": True, "emails": [LATER]}) + "\n", encoding="utf-8")
    fields = {"uid": JOE, "pii": True, "emails": [LATER, *more]}
    (root / "vault" / "joe.md").write_text(render_frontmatter(fields) + "\n", encoding="utf-8")
    with opened(root) as store:
        place = build_attribution_context(store, load_config(root)).contacts_place
        fold_absorbed_contact_records(place, [(JOE, PERSON_UID)])
    assert records(root) == {PERSON_UID: [LATER, *more]}


# --- doctor ---


def _row(root: Path) -> doctor.CheckResult:
    with opened(root) as store:
        return doctor.check_contact_record_owner(load_config(root), store)


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_doctor_names_who_lost_a_contact_record(root: Path) -> None:
    """As an earlier version left it."""
    with opened(root) as store:
        joes = joe_has_another_address_now(store, root)
    assert _row(root).status == "ok"
    meta, body = parse_frontmatter(joes.read_text(encoding="utf-8"))
    meta |= {"uid": PERSON_UID, "emails": [LATER, VALUE]}
    joes.write_text(render_frontmatter(meta) + "\n" + body, encoding="utf-8")
    before = _tree(root)
    row = _row(root)
    assert row.status == "warn" and _tree(root) == before
    assert f"Joe Brown ({JOE}): now under Ada Quill ({PERSON_UID})" in row.detail
    assert "example.com" not in row.detail + (row.fix or "")


def test_doctor_reads_the_pointers_when_the_record_has_no_name(root: Path) -> None:
    text = render_frontmatter({"uid": PERSON_UID, "pii": True, "emails": [LATER, VALUE]})
    (root / "vault").mkdir(exist_ok=True)
    (root / "vault" / "contact-x.md").write_text(text + "\n", encoding="utf-8")
    assert _row(root).status == "ok"
    held = {
        "uid": JOE,
        "field": "emails",
        "key": "0",
        "location": "vault",
        "record": "contact-x.md",
    }
    card = root / "vault" / "sensitivity" / "contact-details" / f"{'1' * 32}.md"
    card.parent.mkdir(parents=True)
    card.write_text(render_frontmatter({"record_id": "1" * 32, "held_in": held}) + "\n", "utf-8")
    row = _row(root)
    assert row.status == "warn" and f"Joe Brown ({JOE})" in row.detail


@pytest.mark.parametrize("title", [LATER, "+1 415 555 0134"])
@pytest.mark.parametrize("has_uid", [True, False])
def test_doctor_shows_no_page_name_that_is_an_address_or_a_number(
    root: Path, title: str, has_uid: bool
) -> None:
    text = page(JOE, "person", "Joe Brown").replace("name: Joe Brown", f'name: "{title}"')
    path = root / "wiki" / JOE_PAGE
    path.write_text(text if has_uid else text.replace(f"uid: {JOE}\n", ""), encoding="utf-8")
    (root / "vault").mkdir(exist_ok=True)
    meta = {"uid": PERSON_UID, "contact_of": title, "pii": True, "emails": [VALUE]}
    (root / "vault" / "contact-x.md").write_text(render_frontmatter(meta) + "\n", "utf-8")
    row = _row(root)
    assert row.status == "warn" and title not in row.detail
    named = JOE if has_uid else "a page whose name looks like an address or a number"
    assert f"{named}: now under Ada Quill" in row.detail


def test_doctor_is_quiet_after_the_repair_the_guide_describes(root: Path) -> None:
    from athenaeum.contact_record_check import _stored_key

    with opened(root) as store:
        joes = file_for(store, root, JOE, "Joe Brown", LATER).path
        file_for(store, root, PERSON_UID, "Ada Quill")
        key = _stored_key(store, load_config(root))
    assert joes is not None and key is not None
    # Her pointer still names the file that is Joe's again.
    held = {"uid": PERSON_UID, "field": "emails", "key": key.of(VALUE), "location": "vault"}
    card = root / "vault" / "sensitivity" / "contact-details" / f"{'1' * 32}.md"
    card.parent.mkdir(parents=True)
    meta = {"record_id": "1" * 32, "held_in": {**held, "record": joes.name}}
    card.write_text(render_frontmatter(meta) + "\n", "utf-8")
    assert _row(root).status == "ok"
    meta["held_in"]["key"] = key.of("gone@home.example.com")
    card.write_text(render_frontmatter(meta) + "\n", "utf-8")
    assert _row(root).status == "warn"


def test_doctor_goes_on_after_a_record_yaml_refuses(root: Path) -> None:
    (root / "vault").mkdir(exist_ok=True)
    text = f"---\nuid: {JOE}\npii: true\nname: Joe Brown\nnote: !!bool x\n---\n"
    (root / "vault" / "contact-x.md").write_text(text, encoding="utf-8")
    (root / "vault" / "contact-y.md").write_text(UNREADABLE["yaml"], encoding="utf-8")
    row = _row(root)
    assert "1 contact record(s) checked; 1 could not be read" in row.detail


def test_doctor_counts_no_file_that_is_no_contact_record(tmp_path: Path) -> None:
    """athenaeum#4567: with no private place set, the records are looked for among the pages,
    where ``init`` puts files that have no frontmatter at all."""
    root = tmp_path / "fresh"
    assert main(["init", "--path", str(root)]) == 0
    assert any(not p.read_text("utf-8").startswith("---") for p in root.rglob("wiki/**/*.md"))
    (root / "wiki" / "damaged.md").write_text(UNREADABLE["yaml"], encoding="utf-8")
    row = _row(root)
    assert row.status == "ok"
    assert "0 contact record(s) checked; 1 could not be read" in row.detail
    (root / "wiki" / "damaged.md").unlink()
    assert "could not be read" not in _row(root).detail


@pytest.mark.parametrize(
    "data",
    [b"", b"uid: aaaa0001\npii: true\n", b"--\nuid: aaaa0001\n---\n", b"\x00\x01\xff\xfe"],
    ids=["empty", "no-line-before", "two-dashes", "binary"],
)
def test_doctor_counts_a_broken_record_in_the_private_place(root: Path, data: bytes) -> None:
    """Every file there is a record, whatever became of it (athenaeum#4567)."""
    (root / "vault").mkdir(exist_ok=True)
    (root / "vault" / "contact-x.md").write_bytes(data)
    assert "0 contact record(s) checked; 1 could not be read" in _row(root).detail


def test_doctor_takes_a_new_name_of_a_page_for_nothing_else(root: Path) -> None:
    with opened(root) as store:
        file_for(store, root, JOE, "Joseph Brown")
    row = _row(root)
    assert row.status == "ok" and "1 have a name that is on no page" in row.detail
    path = root / "wiki" / JOE_PAGE
    text = text_of(root, JOE_PAGE).replace("type: person", "type: person\naliases: [Joseph Brown]")
    path.write_text(text, encoding="utf-8")
    assert "on no page" not in _row(root).detail
