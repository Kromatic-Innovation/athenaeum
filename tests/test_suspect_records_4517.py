# SPDX-License-Identifier: Apache-2.0
"""The value of an attribution suspect is in its private record, once (athenaeum#4517).

Every person, organisation and address here is invented."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import doctor, pii, pii_attribution, suspect_records
from athenaeum._cmd_attribution import NO_RECORD
from athenaeum.cli import main
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import Cards, PointedTo, load_config
from tests.privacy_support import (
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    Model,
    compile_store,
    message,
    note,
    opened,
    page,
    seed,
    text_of,
)
from tests.test_privacy_put_back import cards_of, copies
from tests.test_privacy_put_back_races import POINTER, ready, together
from tests.test_privacy_questions import answer, questions

#: On Ada's page, with a name in it that is somebody else's.
VALUE = "joe.brown@home.example.com"
JOE_UID = "aaaa0003"
WRITERS = [
    pii_attribution.WRITER_PROSE_COMPILE,
    pii_attribution.WRITER_CORRECTION_ADD,
    pii_attribution.WRITER_PII_MIGRATION,
    pii_attribution.WRITER_CONTACT_FOLD,
]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")
    pages = {
        PERSON_PAGE: page(PERSON_UID, "person", "Ada Quill"),
        f"{JOE_UID}-joe-brown.md": page(JOE_UID, "person", "Joe Brown"),
    }
    return seed(tmp_path / "k", MAPPED, pages=pages)


def context_of(store: Any, root: Path) -> pii_attribution.AttributionContext:
    return pii_attribution.build_attribution_context(store, load_config(root))


def park(
    store: Any,
    root: Path,
    value: str = VALUE,
    uid: str = PERSON_UID,
    writer: str = pii_attribution.WRITER_CORRECTION_ADD,
    shadow: bool = True,
) -> Path:
    context = context_of(store, root)
    verdict = pii_attribution.AttributionVerdict(
        disposition=pii_attribution.DISPOSITION_SUSPECT,
        checks=(pii_attribution.CheckEvidence(check_id=pii_attribution.CHECK_D2_HELD_ELSEWHERE),),
        candidates=(JOE_UID,),
        value_key=pii_attribution.value_key_for(context, value),
    )
    return pii_attribution.park_suspect(
        context,
        value,
        verdict,
        target_uid=uid,
        target_name="Ada Quill",
        writer=writer,
        source_ref="raw/sessions/note.md",
        shadow=shadow,
    )


def with_its_value(path: Path, value: str = VALUE) -> str:
    """Make the suspect file at *path* one as earlier versions wrote it."""
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    meta.pop("record", None)
    text = render_frontmatter({"value": value, **meta}) + "\n" + body
    path.write_text(text, encoding="utf-8")
    return text


def suspects(root: Path) -> list[Path]:
    return sorted(root.rglob("_attribution/suspects/*.md"))


def met(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A run takes the value off Ada's page and parks it; the suspect."""
    note(root, 0, "Ada Quill gave another address today.\n")
    model = Model({VALUE: "match"}, merge={"Ada Quill": f"Write to {VALUE} on weekdays."})
    compile_store(root, model, monkeypatch)
    (suspect,) = suspects(root)
    return suspect


def shown(root: Path, suspect: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    capsys.readouterr()
    assert main(["attribution", "show", suspect.stem, "--path", str(root), "--json"]) == 0
    found: dict[str, Any] = json.loads(capsys.readouterr().out)
    return found


def place(root: Path, suspect: Path, how: str) -> int:
    return main(["attribution", "place", suspect.stem, "--as", how, "--path", str(root)])


def through_the_pointer(root: Path) -> str | None:
    """What the pointer on Ada's page leads to."""
    (record_id,) = POINTER.findall(" ".join(text_of(root, PERSON_PAGE).split()))
    with opened(root) as store:
        value: str | None = store.vault.read("contact-details", record_id)
    return value


# --- a new suspect ---


def test_a_run_stores_the_value_once_and_the_suspect_names_its_record(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    suspect = met(root, monkeypatch)
    (card,) = cards_of(root)
    assert copies(root, VALUE) == {card.relative_to(root).as_posix()}
    assert card.stem in suspect.read_text(encoding="utf-8")
    assert card.stem in text_of(root, PERSON_PAGE)
    assert shown(root, suspect, capsys)["value"] == VALUE


def file_on(store: Any, root: Path, uid: str, value: str = VALUE) -> None:
    """The contact record of *uid* has *value*."""
    pii.record_contact_value(
        context_of(store, root).contacts_place,
        value,
        uid=uid,
        name="Somebody",
        usage_class=pii.USAGE_CLASS_UNCLASSIFIED,
        field="emails",
        source="a note",
        observed_at="2024-01-01T00:00:00Z",
    )


@pytest.mark.parametrize("filed", [None, PERSON_UID], ids=["nowhere", "on-the-persons-record"])
@pytest.mark.parametrize("writer", WRITERS)
def test_each_writer_leaves_one_copy(
    root: Path, capsys: pytest.CaptureFixture[str], writer: str, filed: str | None
) -> None:
    with opened(root) as store:
        if filed is not None:
            file_on(store, root, filed)
        suspect = park(store, root, writer=writer)
        before = suspect.read_bytes()
        assert park(store, root, writer=writer) == suspect and suspect.read_bytes() == before
    (card,) = cards_of(root)
    (copy,) = copies(root, VALUE)
    assert ("sensitivity/" in copy) is (filed is None)
    assert card.stem in suspect.read_text(encoding="utf-8")
    assert shown(root, suspect, capsys)["value"] == VALUE


def put_down(go: str, root: str) -> None:
    with opened(Path(root)) as store:
        ready(go)
        park(store, Path(root))
    print("done")


def test_two_processes_that_park_one_value_make_one_suspect(root: Path, tmp_path: Path) -> None:
    with opened(root) as store:
        context_of(store, root)  # makes the key, which is not what is raced for here
    assert together(tmp_path, put_down, (str(root),), (str(root),)) == ["done", "done"]
    (suspect,) = suspects(root)
    with opened(root) as store:
        assert pii_attribution.settle_suspects(store, load_config(root)) == 0
        (found,) = pii_attribution.iter_parked_suspects(
            suspect.parents[2], read=pii_attribution.suspect_value_reader(context_of(store, root))
        )
    assert found.value == VALUE


def test_a_fold_that_takes_the_contact_record_away_keeps_the_value(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The record of a page's value named the contact record that is folded into another, and
    the value is not carried over."""
    from athenaeum.contact_record_fold import fold_absorbed_contact_records

    suspect = met(root, monkeypatch)
    assert place(root, suspect, "own") == 0
    (contact,) = copies(root, VALUE)
    assert "sensitivity/" not in contact
    narrow = pii_attribution.AttributionVerdict(
        disposition=pii_attribution.DISPOSITION_NON_PERSONAL,
        checks=(pii_attribution.CheckEvidence(check_id=pii_attribution.CHECK_D1_NARROW),),
        candidates=(),
        value_key=suspect.stem.partition("-")[0],
    )
    monkeypatch.setattr(pii_attribution, "check_contact_attribution", lambda *a, **k: narrow)
    monkeypatch.setattr(pii_attribution, "is_d1_narrow", lambda verdict: verdict is narrow)
    with opened(root) as store:
        context = context_of(store, root)
        folded = fold_absorbed_contact_records(
            context.contacts_place, [(PERSON_UID, JOE_UID)], attribution_context=context
        )
    assert folded.records_folded == 1
    # The retired contact record is kept aside by the fold, as before.
    (copy,) = [name for name in copies(root, VALUE) if not name.endswith(".retired")]
    assert "sensitivity/" in copy
    assert through_the_pointer(root) == VALUE
    assert shown(root, suspect, capsys)["value"] == VALUE


MARK = {"value": True, "reason": "asked us"}


@pytest.mark.parametrize("shape", ["uid", "named-after-him"])
@pytest.mark.parametrize("held_back", [False, True], ids=["carried", "held-back"])
def test_a_fold_that_carries_all_leaves_the_suspect_its_value(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    held_back: bool,
    shape: str,
) -> None:
    """The fold takes over the mark, the end and the text too (athenaeum#4556). A value the
    attribution holds back is in its suspect only: not in the text of the record that stays."""
    from athenaeum.contact_record_fold import fold_absorbed_contact_records

    suspect = met(root, monkeypatch)
    assert place(root, suspect, f"other:{JOE_UID}") == 0
    joes = _contact(root)
    meta, _ = parse_frontmatter(joes.read_text(encoding="utf-8"))
    assert meta["uid"] == JOE_UID and VALUE in meta["emails"]
    meta |= {"do_not_email": MARK, "identifier": VALUE, "valid_until": "2020-01-01"}
    if shape == "named-after-him":
        del meta["uid"]
        joes = joes.rename(joes.with_name(f"{JOE_UID}.md"))
    joes.write_text(render_frontmatter(meta) + "\nBy hand.\n", encoding="utf-8")
    if held_back:
        narrow = pii_attribution.AttributionVerdict(
            disposition=pii_attribution.DISPOSITION_NON_PERSONAL,
            checks=(pii_attribution.CheckEvidence(check_id=pii_attribution.CHECK_D1_NARROW),),
            candidates=(),
            value_key=suspect.stem.partition("-")[0],
        )
        monkeypatch.setattr(pii_attribution, "check_contact_attribution", lambda *a, **k: narrow)
        monkeypatch.setattr(pii_attribution, "is_d1_narrow", lambda verdict: verdict is narrow)
    with opened(root) as store:
        context = context_of(store, root)
        folded = fold_absorbed_contact_records(
            context.contacts_place, [(JOE_UID, PERSON_UID)], attribution_context=context
        )
    assert folded.records_folded == 1 and folded.errors == []
    (stays,) = (p for p in (root / "vault").glob("*.md") if pii.uid_on_record(p) == PERSON_UID)
    text = stays.read_text(encoding="utf-8")
    assert "By hand." in text and "asked us" in text
    assert (VALUE in text) is not held_back
    assert through_the_pointer(root) == VALUE
    assert shown(root, suspect, capsys)["value"] == VALUE


def test_a_refused_merge_leaves_the_suspects_as_they_are(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.contact_record_fold import refuse_unreadable_contacts

    suspect = met(root, monkeypatch)
    broken = f"---\nuid: {JOE_UID}\nname: [Joe\n---\n"
    (root / "vault" / "joe.md").write_text(broken, encoding="utf-8")
    before = {p: p.read_bytes() for p in (root / "vault").rglob("*") if p.is_file()}
    with opened(root) as store:
        assert refuse_unreadable_contacts(store, [{"uid": JOE_UID, "type": "person"}])
    assert {p: p.read_bytes() for p in (root / "vault").rglob("*") if p.is_file()} == before
    assert shown(root, suspect, capsys)["value"] == VALUE


def test_a_place_chosen_later_leaves_the_suspects_readable(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import yaml

    from tests.privacy_support import UNMAPPED

    (root / "athenaeum.yaml").write_text(yaml.safe_dump(UNMAPPED), encoding="utf-8")
    with opened(root) as store:
        suspect = park(store, root)
    before = cards_of(root)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(MAPPED), encoding="utf-8")
    assert shown(root, suspect, capsys)["value"] == VALUE
    with opened(root) as store:
        moved = park(store, root)
    assert moved.name == suspect.name and cards_of(root) == before
    assert shown(root, moved, capsys)["value"] == VALUE


# --- placing it ---


@pytest.mark.parametrize(
    ("how", "places"),
    [("own", 1), ("alias:role-inbox", 1), (f"other:{JOE_UID}", 2)],
    ids=["own", "alias", "somebody-else"],
)
def test_placing_leaves_one_copy_and_the_page_still_leads_to_it(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    how: str,
    places: int,
) -> None:
    """On somebody else's contact record it may be by mistake: the private record keeps it."""
    suspect = met(root, monkeypatch)
    assert place(root, suspect, how) == 0
    assert _settled(root) == 0 and len(copies(root, VALUE)) == places
    assert VALUE in _contact(root).read_text(encoding="utf-8")
    assert through_the_pointer(root) == VALUE
    assert shown(root, suspect, capsys)["value"] == VALUE


def _contact(root: Path) -> Path:
    """The contact record that has the value; under a name that says nothing of its address,
    as the file of a person who has had others."""
    (copy,) = [
        name
        for name in copies(root, VALUE)
        if "sensitivity/" not in name and not name.endswith(".retired")
    ]
    return (root / copy).rename((root / copy).with_name(f"contact-{len(copy)}.md"))


def _taken_off(contact: Path) -> None:
    text = contact.read_text(encoding="utf-8")
    contact.write_text(text.replace(VALUE, "other@home.example.com"), encoding="utf-8")


def _to_former(contact: Path) -> None:
    meta, body = parse_frontmatter(contact.read_text(encoding="utf-8"))
    meta |= {"former_emails": meta["emails"], "emails": ["new@home.example.com"]}
    contact.write_text(render_frontmatter(meta) + "\n" + body, encoding="utf-8")


def _renamed(contact: Path) -> None:
    contact.rename(contact.with_name("renamed-contact-record.md"))


@pytest.mark.parametrize("change", [_to_former, _renamed])
def test_a_contact_record_that_is_changed_still_leads_to_the_value(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: Any
) -> None:
    """A newer address moves the old one to ``former_emails``; a merge renames the record."""
    suspect = met(root, monkeypatch)
    assert place(root, suspect, "own") == 0
    change(_contact(root))
    assert through_the_pointer(root) == VALUE
    assert shown(root, suspect, capsys)["value"] == VALUE


@pytest.mark.parametrize("known", [False, True], ids=["new", "known-from-the-other-page"])
@pytest.mark.parametrize("change", [_taken_off, Path.unlink], ids=["taken-off", "erased"])
def test_a_suspect_does_not_rely_on_the_contact_record_of_somebody_else(
    root: Path, monkeypatch: pytest.MonkeyPatch, change: Any, known: bool
) -> None:
    """The address is on Joe's contact record by mistake and is taken off there, by hand or by
    a sync that brings another version of the file. Then it can still be placed on Ada's."""
    with opened(root) as store:
        file_on(store, root, JOE_UID)
    contact = _contact(root)
    if known:  # a page has it, and its private record names Joe's contact record
        note(root, 0, page("bbbb0001", "company", "Moss", f"Write to {VALUE} on weekdays."))
        compile_store(root, Model({VALUE: "match"}), monkeypatch)
        assert len(copies(root, VALUE)) == 1 and len(cards_of(root)) == 1
    with opened(root) as store:
        suspect = park(store, root)
    assert _settled(root) == 0 and len(copies(root, VALUE)) == 2 and len(cards_of(root)) == 1
    change(contact)
    assert place(root, suspect, "own") == 0
    (copy,) = copies(root, VALUE)
    assert "sensitivity/" not in copy and copy != contact.relative_to(root).as_posix()


def test_a_suspect_for_a_page_that_is_no_person_keeps_its_value_when_it_is_placed(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (root / "wiki" / "bbbb0001-moss.md").write_text(page("bbbb0001", "company", "Moss"))
    with opened(root) as store:
        suspect = park(store, root, uid="bbbb0001")
    assert place(root, suspect, f"other:{JOE_UID}") == 0
    assert f"placed_on: {JOE_UID}" in suspect.read_text(encoding="utf-8")
    assert len(copies(root, VALUE)) == 2
    _taken_off(_contact(root))
    assert shown(root, suspect, capsys)["value"] == VALUE


@pytest.mark.parametrize("change", [_taken_off, Path.unlink], ids=["taken-off", "erased"])
def test_a_placement_on_the_wrong_person_can_be_corrected(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: Any
) -> None:
    suspect = met(root, monkeypatch)
    assert place(root, suspect, f"other:{JOE_UID}") == 0
    capsys.readouterr()
    assert place(root, suspect, "own") == 1
    said = capsys.readouterr()
    assert f"The contact record of {JOE_UID} has this value. Take it off there" in said.err
    assert VALUE not in said.err + said.out
    change(_contact(root))
    compile_store(root, Model({}), monkeypatch)
    assert shown(root, suspect, capsys)["value"] == VALUE and through_the_pointer(root) == VALUE
    assert place(root, suspect, "own") == 0
    assert f"placed_on: {PERSON_UID}" in suspect.read_text(encoding="utf-8")
    (copy,) = copies(root, VALUE)
    assert pii.uid_on_record(root / copy) == PERSON_UID
    assert through_the_pointer(root) == VALUE


JOE_PAGE = f"{JOE_UID}-joe-brown.md"
BOB_UID = "aaaa0005"
BOB_PAGE = f"{BOB_UID}-bob-green.md"


def merge(root: Path, gone: str, into: str) -> None:
    """The owner approves that the page *gone* is folded into the page *into*."""
    from athenaeum.merge_resolution import resolve_merge
    from athenaeum.pending_merges import parse_pending_merges

    fold = ["--into", into, "--source", gone, "--rationale", "one person", "--apply"]
    assert main(["decisions", "propose-fold", *fold, "--path", str(root)]) == 0
    queue = root / "wiki" / "_pending_merges.md"
    with opened(root) as store:
        (waits,) = [m for m in parse_pending_merges(queue) if not m.resolved]
        assert resolve_merge(queue, waits.id, "approve", store=store)["ok"]


def undo(root: Path, folded: str) -> None:
    command = ["decisions", "unfold", folded.removesuffix(".md"), "--apply"]
    assert main([*command, "--path", str(root)]) == 0


@pytest.mark.parametrize("merges", [1, 2])
@pytest.mark.parametrize(("first", "places"), [("placed", 1), ("waits", 2)])
def test_placing_after_the_person_was_merged_into_another(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first: str,
    places: int,
    merges: int,
) -> None:
    """It lands on the person who stayed, or is there; nobody is told to take it off. Placed
    after the merge, the private record keeps it, because the merge can be undone."""
    (root / "wiki" / BOB_PAGE).write_text(page(BOB_UID, "person", "Bob Green"), encoding="utf-8")
    suspect = met(root, monkeypatch)
    if first == "placed":
        assert place(root, suspect, "own") == 0
    merge(root, PERSON_PAGE, JOE_PAGE)
    stayed = JOE_UID
    if merges == 2:
        merge(root, JOE_PAGE, BOB_PAGE)
        stayed = BOB_UID
    for _ in range(2):
        compile_store(root, Model({}), monkeypatch)
    said = []
    for _ in range(2):
        capsys.readouterr()
        assert place(root, suspect, "own") == 0
        read = capsys.readouterr()
        said.append(read.out)
        assert "ake it off" not in read.out + read.err and VALUE not in read.out + read.err
    there = f"{PERSON_UID} was merged into {stayed}, whose contact record has the value already"
    assert [there in text for text in said] == [first == "placed", True]
    for other in suspects(root):  # a merge parks the value for the one who stays as well
        assert place(root, other, "own") == 0
    live = [name for name in copies(root, VALUE) if not name.endswith(".retired")]
    (filed,) = [name for name in live if "sensitivity/" not in name]
    assert pii.uid_on_record(root / filed) == stayed and len(live) == places
    assert shown(root, suspect, capsys)["value"] == VALUE and _settled(root) == 0


@pytest.mark.parametrize(
    ("first", "merges", "again"),
    [
        ("waits", 1, False),
        ("waits", 1, True),
        ("waits", 2, False),
        ("waits", 2, True),
        ("placed", 1, False),
        ("placed", 1, True),
        ("placed", 2, False),
        ("placed", 2, True),
    ],
)
def test_a_value_placed_after_a_merge_that_was_undone(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first: str,
    merges: int,
    again: bool,
) -> None:
    """Ada is somebody else again. Placed before the merge, the value is on her own contact
    record again and nowhere else (athenaeum#4558). Placed after it, the owner takes it off the
    contact record of the other person, and it is not lost."""
    (root / "wiki" / BOB_PAGE).write_text(page(BOB_UID, "person", "Bob Green"), encoding="utf-8")
    suspect = met(root, monkeypatch)
    if first == "placed":
        assert place(root, suspect, "own") == 0
    chain = [(PERSON_PAGE, JOE_PAGE), (JOE_PAGE, BOB_PAGE)][:merges]
    for gone, into in chain:
        merge(root, gone, into)
    compile_store(root, Model({}), monkeypatch)
    assert place(root, suspect, "own") == 0
    for gone, _ in reversed(chain):
        undo(root, gone)
    compile_store(root, Model({}), monkeypatch)
    if first == "placed":
        if again:
            assert place(root, suspect, "own") == 0
        records = [name for name in copies(root, VALUE) if "/_attribution/" not in name]
        (filed,) = [name for name in records if "sensitivity/" not in name]
        assert pii.uid_on_record(root / filed) == PERSON_UID
        return
    if again:
        capsys.readouterr()
        assert place(root, suspect, "own") == 1
        assert "Take it off there" in capsys.readouterr().err
    _taken_off(_contact(root))
    compile_store(root, Model({}), monkeypatch)
    assert shown(root, suspect, capsys)["value"] == VALUE
    assert place(root, suspect, "own") == 0
    assert pii.uid_on_record(_contact(root)) == PERSON_UID


def _deleted(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (root / "wiki" / PERSON_PAGE).unlink()


def _retired(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "x"]):
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *command]
        subprocess.run(git, cwd=root, check=True, capture_output=True)
    retire = ["retire", "--uids", f"page:{PERSON_UID}", "--reason", "x", "--apply"]
    assert main([*retire, "--path", str(root)]) == 0


def _moved_whole(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import yaml

    settings = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    rule = {"name": "own", "select": {"label": "personal"}, "to": {"store": "vault"}}
    settings["privacy"] = {"rules": [rule]}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")
    path = root / "wiki" / PERSON_PAGE
    labelled = path.read_text(encoding="utf-8").replace(
        "type: person", "type: person\naccess: personal", 1
    )
    path.write_text(labelled, encoding="utf-8")
    compile_store(root, Model({}), monkeypatch)
    assert not path.exists()


@pytest.mark.parametrize("goes", [_deleted, _retired, _moved_whole])
def test_a_page_that_goes_after_the_merge_was_undone_is_not_the_other_person(
    root: Path, monkeypatch: pytest.MonkeyPatch, goes: Any
) -> None:
    suspect = met(root, monkeypatch)
    merge(root, PERSON_PAGE, JOE_PAGE)
    undo(root, PERSON_PAGE)
    goes(root, monkeypatch)
    assert place(root, suspect, "own") == 0
    assert pii.uid_on_record(_contact(root)) == PERSON_UID
    assert f"placed_on: {PERSON_UID}" in suspect.read_text(encoding="utf-8")


def test_a_merge_that_leads_nowhere_places_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    suspect = met(root, monkeypatch)
    merge(root, PERSON_PAGE, JOE_PAGE)
    (root / "wiki" / JOE_PAGE).unlink()
    before = copies(root, VALUE)
    capsys.readouterr()
    assert place(root, suspect, "own") == 1
    assert "cannot be told" in capsys.readouterr().err and copies(root, VALUE) == before


def test_no_advice_when_the_suspect_would_lose_the_value(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The value is on two contact records, by hand, and in no private record."""
    suspect = met(root, monkeypatch)
    assert place(root, suspect, "own") == 0
    contact = _contact(root)
    text = contact.read_text(encoding="utf-8").replace(PERSON_UID, JOE_UID)
    contact.with_name("contact-joe.md").write_text(text, encoding="utf-8")
    capsys.readouterr()
    assert place(root, suspect, "own") == 1
    said = capsys.readouterr().err
    assert f"The contact record of {JOE_UID} has this value" in said and "Take it" not in said


def test_the_owner_erases_a_value_that_was_placed_on_somebody_else(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Off the contact record, and the private record the suspect names is deleted."""
    suspect = met(root, monkeypatch)
    assert place(root, suspect, f"other:{JOE_UID}") == 0
    _taken_off(_contact(root))
    (card,) = cards_of(root)
    assert card.stem in suspect.read_text(encoding="utf-8")
    card.unlink()
    compile_store(root, Model({}), monkeypatch)
    assert copies(root, VALUE) == set() and shown(root, suspect, capsys)["value"] is None


def _left_to_joe(store: Any, root: Path) -> None:
    """The private record names Joe's contact record, as an earlier version left it."""
    context = context_of(store, root)
    records = pii_attribution._records(context)
    held_in = records.on_a_contact(VALUE, {JOE_UID})
    cards = records._cards(VALUE)
    assert held_in is not None and cards is not None
    assert cards.leave_to(cards_of(root)[0].stem, held_in)


@pytest.mark.parametrize("version", ["0.39", "names-his-record"])
def test_a_value_an_earlier_version_placed_on_somebody_else_is_taken_back(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], version: str
) -> None:
    suspect = met(root, monkeypatch)
    assert place(root, suspect, f"other:{JOE_UID}") == 0
    with opened(root) as store:
        _left_to_joe(store, root)
    assert len(copies(root, VALUE)) == 1
    if version == "0.39":  # it has the value in the file, and does not say where it went
        meta, body = parse_frontmatter(with_its_value(suspect))
        meta.pop("placed_on")
        suspect.write_text(render_frontmatter(meta) + "\n" + body, encoding="utf-8")
    assert (_settled(root), _settled(root)) == (1, 0)
    assert VALUE not in suspect.read_text(encoding="utf-8") and len(copies(root, VALUE)) == 2
    _taken_off(_contact(root))
    assert shown(root, suspect, capsys)["value"] == VALUE and place(root, suspect, "own") == 0
    assert len(copies(root, VALUE)) == 1


def test_a_suspect_parked_while_another_one_is_settled_gets_its_value_back(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`storage migrate-pii` parks without the run lock. Here it does so after the run looked
    for other suspects, and before the private record names Ada's contact record."""
    with opened(root) as store:
        park(store, root)
        file_on(store, root, PERSON_UID)
        parked: list[Path] = []
        leave_to = Cards.leave_to

        def between(cards: Cards, record_id: str, held_in: Any) -> bool:
            parked.append(park(store, root, uid=JOE_UID))
            return leave_to(cards, record_id, held_in)

        with monkeypatch.context() as patched:
            patched.setattr(Cards, "leave_to", between)
            assert pii_attribution.settle_suspects(store, load_config(root)) == 1
    (for_joe,) = parked
    assert len(copies(root, VALUE)) == 1  # both rely on Ada's contact record now
    assert (_settled(root), _settled(root)) == (1, 0) and len(copies(root, VALUE)) == 2
    _taken_off(_contact(root))
    assert shown(root, for_joe, capsys)["value"] == VALUE


@pytest.mark.parametrize(
    ("how", "reason"),
    [
        ("emptied", "this store had settings"),
        ("gone", "this store had settings"),
        ("unreadable", "cannot be read"),
    ],
)
def test_lost_settings_are_not_called_a_missing_suspect(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    how: str,
    reason: str,
) -> None:
    suspect = met(root, monkeypatch)
    settings = root / "athenaeum.yaml"
    settings.unlink()
    if how == "emptied":
        settings.write_text("", encoding="utf-8")
    elif how == "unreadable":
        settings.mkdir()
    capsys.readouterr()
    for command in (["show"], ["place", "--as", "own"]):
        assert main(["attribution", *command, suspect.stem, "--path", str(root)]) == 1
        said = capsys.readouterr().err
        assert reason in said and "no parked suspect" not in said


def test_placing_one_suspect_leaves_the_value_to_another_one(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with opened(root) as store:
        for_joe, for_ada = park(store, root, uid=JOE_UID), park(store, root)
    assert place(root, for_joe, "own") == 0
    (filed,) = [name for name in copies(root, VALUE) if "sensitivity/" not in name]
    _taken_off((root / filed).rename(root / "vault" / "contact-joe.md"))
    assert shown(root, for_ada, capsys)["value"] == VALUE and place(root, for_ada, "own") == 0
    assert len(copies(root, VALUE)) == 1


@pytest.mark.parametrize("keeps", [True, False], ids=["duplicate", "no-page-left"])
def test_a_contact_record_that_is_retired(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], keeps: bool
) -> None:
    """A duplicate goes and the kept one has the value. A record whose person has no page any
    more goes with what is on it."""
    suspect = met(root, monkeypatch)
    assert place(root, suspect, "own") == 0
    contact = _contact(root)
    kept = contact.with_name("contact-the-other-one.md")
    if keeps:
        kept.write_bytes(contact.read_bytes())
    with opened(root) as store:
        pii.retire_contact_record(
            context_of(store, root).contacts_place,
            contact,
            folded_into=PERSON_UID if keeps else None,
            reason="test",
            canonical_record=kept if keeps else None,
        )
    left = VALUE if keeps else None
    assert through_the_pointer(root) == left and shown(root, suspect, capsys)["value"] == left


@pytest.mark.parametrize("change", [_taken_off, Path.unlink], ids=["taken-off", "erased"])
def test_what_is_taken_off_the_contact_record_does_not_come_back(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: Any
) -> None:
    suspect = met(root, monkeypatch)
    assert place(root, suspect, "own") == 0
    change(_contact(root))
    assert through_the_pointer(root) is None and shown(root, suspect, capsys)["value"] is None
    assert main(["attribution", "show", suspect.stem, "--path", str(root)]) == 0
    assert NO_RECORD in capsys.readouterr().out
    assert place(root, suspect, "own") == 1
    assert "was not placed" in capsys.readouterr().err
    compile_store(root, Model({}), monkeypatch)
    assert copies(root, VALUE) == set()


def test_a_suspect_whose_record_is_gone_is_not_guessed_about(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    suspect = met(root, monkeypatch)
    (card,) = cards_of(root)
    card.unlink()
    assert shown(root, suspect, capsys)["value"] is None and place(root, suspect, "own") == 1
    assert copies(root, VALUE) == set()


def test_the_record_stays_when_the_owner_lets_the_value_on_the_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with opened(root) as store:
        suspect = park(store, root)
    text = page("bbbb0001", "company", "Moss", f"Write to {VALUE} on weekdays.")
    note(root, 0, text)
    compile_store(root, Model({}), monkeypatch)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied
    assert VALUE in text_of(root, "bbbb0001-moss.md") and len(cards_of(root)) == 1
    assert shown(root, suspect, capsys)["value"] == VALUE
    read: list[int] = []
    monkeypatch.setattr(PointedTo, "by_card", lambda self: read.append(1))
    compile_store(root, Model({}), monkeypatch)
    assert read == [] and len(cards_of(root)) == 1  # it is not looked for again on each run


# --- suspects from before ---


def _settled(root: Path, limit: int = 500) -> int:
    with opened(root) as store:
        return pii_attribution.settle_suspects(store, load_config(root), limit=limit)


def _row(root: Path) -> str:
    with opened(root) as store:
        detail: str = doctor.check_attribution_files(load_config(root), store).detail
    return detail


def test_suspects_from_before_are_changed_a_few_at_a_time(
    root: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    values = [f"joe.brown{n}@home.example.com" for n in range(3)]
    with opened(root) as store:
        files = [park(store, root, value) for value in values]
    for card in cards_of(root):
        card.unlink()
    for path, value in zip(files, values, strict=True):
        with_its_value(path, value)
    assert "3 parked value(s)" in _row(root)
    assert shown(root, files[0], capsys)["value"] == values[0]
    assert (_settled(root, limit=2), "1 parked value(s)" in _row(root)) == (2, True)
    assert (_settled(root), "parked value(s)" in _row(root)) == (1, False)
    before = [path.read_bytes() for path in files]
    assert _settled(root) == 0 and [path.read_bytes() for path in files] == before
    for path, value in zip(files, values, strict=True):
        assert shown(root, path, capsys)["value"] == value
        (copy,) = copies(root, value)
        assert "sensitivity/" in copy
    assert "joe.brown" not in caplog.text


def test_a_run_changes_them_and_a_dry_run_does_not(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with opened(root) as store:
        suspect = park(store, root)
    for card in cards_of(root):
        card.unlink()
    before = with_its_value(suspect)
    assert main(["run", "--dry-run", "--path", str(root)]) == 0
    assert suspect.read_text(encoding="utf-8") == before and cards_of(root) == []
    compile_store(root, Model({}), monkeypatch)
    assert VALUE not in suspect.read_text(encoding="utf-8") and len(cards_of(root)) == 1


class _Killed(BaseException):
    pass


def test_a_stop_between_the_record_and_the_file_loses_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with opened(root) as store:
        suspect = park(store, root)
    for card in cards_of(root):
        card.unlink()
    before = with_its_value(suspect)

    def killed(*args: Any) -> None:
        raise _Killed

    with monkeypatch.context() as patched:
        patched.setattr(suspect_records, "refer", killed)
        with pytest.raises(_Killed):
            _settled(root)
    assert suspect.read_text(encoding="utf-8") == before
    (card,) = cards_of(root)
    assert VALUE in card.read_text(encoding="utf-8")
    assert _settled(root) == 1 and cards_of(root) == [card]
    assert copies(root, VALUE) == {card.relative_to(root).as_posix()}


@pytest.mark.parametrize("broken", ["file", "key"])
def test_what_cannot_be_read_is_left_as_it_is(root: Path, broken: str) -> None:
    with opened(root) as store:
        suspect = park(store, root)
    for card in cards_of(root):
        card.unlink()
    with_its_value(suspect)
    if broken == "file":
        suspect.write_bytes(b"---\nvalue: \xff\n---\n")
    else:
        (key,) = root.rglob("_attribution/_key")
        key.unlink()
    before = suspect.read_bytes()
    assert _settled(root) == 0
    assert suspect.read_bytes() == before and cards_of(root) == []


def test_a_file_an_older_version_wrote_again_is_changed_again(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It parks the same suspect: it takes the rest of the file along, writes the value in and
    drops the field it does not know. A reference alone it passes over."""
    suspect = met(root, monkeypatch)
    (card,) = cards_of(root)
    with_its_value(suspect)
    assert _settled(root) == 1 and cards_of(root) == [card]
    assert copies(root, VALUE) == {card.relative_to(root).as_posix()}
    assert card.stem in suspect.read_text(encoding="utf-8")


# --- the question to the model ---


def _requests(root: Path) -> list[dict[str, Any]]:
    asked: list[dict[str, Any]] = []

    def create(**params: Any) -> Any:
        asked.append(params)
        return message("no answer")  # nothing is written down about it

    client: Any = SimpleNamespace(messages=SimpleNamespace(create=create))
    with opened(root) as store:
        context = context_of(store, root)
        pii_attribution.escalate_shadow_suspects(context, client=client, config=context.config)
    return asked


def test_the_model_is_sent_what_it_was_sent_before(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspect = met(root, monkeypatch)
    (card,) = cards_of(root)
    text = suspect.read_text(encoding="utf-8").replace("shadow: false", "shadow: true")
    suspect.write_text(text, encoding="utf-8")
    now = _requests(root)
    with_its_value(suspect)
    assert len(now) == 1 and _requests(root) == now
    assert VALUE in json.dumps(now) and card.stem not in json.dumps(now)
    suspect.write_text(text, encoding="utf-8")
    card.unlink()
    assert _requests(root) == []  # nothing is asked about a value that is gone
