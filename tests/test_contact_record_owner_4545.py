# SPDX-License-Identifier: Apache-2.0
"""A contact record is only ever the one of the person its ``uid`` names (athenaeum#4545).

Every person, organisation and address here is invented."""

from __future__ import annotations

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


def test_two_processes_that_file_one_address_for_two_people(root: Path, tmp_path: Path) -> None:
    """The first one has it; the other is told that it is somebody else's."""
    with opened(root) as store:
        build_attribution_context(store, load_config(root))
    said = _together(
        tmp_path, (str(root), JOE, "Joe", VALUE), (str(root), PERSON_UID, "Ada", VALUE)
    )
    assert sorted(said) == ["minted", "other-entity"]
    assert [found for found in records(root).values() if found] == [[VALUE]]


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


def test_doctor_takes_a_new_name_of_a_page_for_nothing_else(root: Path) -> None:
    with opened(root) as store:
        file_for(store, root, JOE, "Joseph Brown")
    row = _row(root)
    assert row.status == "ok" and "1 have a name that is on no page" in row.detail
    path = root / "wiki" / JOE_PAGE
    text = text_of(root, JOE_PAGE).replace("type: person", "type: person\naliases: [Joseph Brown]")
    path.write_text(text, encoding="utf-8")
    assert "on no page" not in _row(root).detail
