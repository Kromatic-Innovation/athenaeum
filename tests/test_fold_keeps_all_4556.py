# SPDX-License-Identifier: Apache-2.0
"""The fold of a contact record carries all it says, not only its addresses (athenaeum#4556).

Every person, organisation and address here is invented."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from athenaeum import doctor, pii
from athenaeum.cli import main
from athenaeum.contact_record_fold import carry_the_rest, fold_absorbed_contact_records
from athenaeum.merge_resolution import resolve_merge
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.pii_attribution import build_attribution_context
from athenaeum.request_context import REMOTE_CALL
from athenaeum.storage import load_config
from tests.privacy_support import MAPPED, PERSON_UID, Model, compile_store, opened, page, seed

ADA, KIT = "ada@home.example.com", "kit@home.example.com"
OTHER = "aaaa0003"
STAYS, GONE = "ada-quill.md", "ada-q.md"
MARK = {"value": True, "reason": "asked us", "date": "2024-01-02"}
SECTIONS = {"notes": {"first": {"text": "Private words."}}}
#: What a record can say besides its addresses.
ALL: dict[str, Any] = {
    "do_not_email": MARK,
    "identifier": KIT,
    "valid_until": "2020-01-01",
    "bounce_diagnostic": "550",
    "sections": SECTIONS,
    "role": "chair",
}
GENERATED = (
    "Contact record for a value in 'emails', minted by a unclassified write (issue "
    "athenaeum#2212). This record is outside the corpus: not embedded, recalled, or "
    "merge-eligible.\n"
)
NO_PERMISSION = pytest.param(
    "no-permission", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root may read all")
)
FOLDS = ["onto-a-record", "onto-a-new-one", "two-of-one-person"]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    pages = {
        STAYS: page(PERSON_UID, "person", "Ada Quill"),
        GONE: page(OTHER, "person", "Ada Q"),
    }
    path = seed(tmp_path / "k", MAPPED, pages=pages)
    (path / "vault").mkdir(exist_ok=True)
    return path


def record(root: Path, name: str, uid: str, body: str = "", /, **fields: Any) -> Path:
    path = root / "vault" / name
    text = render_frontmatter({"uid": uid, "pii": True, **fields}) + "\n" + body
    path.write_text(text, encoding="utf-8")
    return path


def fold(root: Path, how: str, body: str = "By hand.\n", /, **fields: Any) -> tuple[dict, str]:
    """The record that stays, after the fold *how* of one with *fields* and *body*."""
    keep = root / "vault" / f"{PERSON_UID}.md"
    if how == "two-of-one-person":
        keep = record(root, f"{PERSON_UID}-ada.md", PERSON_UID, "Hers.\n", emails=[ADA])
        record(root, "kit.md", PERSON_UID, body, emails=[KIT], **fields)
        assert main(["repair", "--contact-records", "--apply", "--knowledge-root", str(root)]) == 0
    else:
        if how == "onto-a-record":
            keep = record(root, "ada.md", PERSON_UID, "Hers.\n", emails=[ADA])
        record(root, "kit.md", OTHER, body, emails=[KIT], **fields)
        run_fold(root)
    assert not (root / "vault" / "kit.md").exists()
    return parse_frontmatter(keep.read_text(encoding="utf-8"))


def run_fold(root: Path) -> None:
    with opened(root) as store:
        place = build_attribution_context(store, load_config(root)).contacts_place
        assert not fold_absorbed_contact_records(place, [(OTHER, PERSON_UID)]).errors


def answer(root: Path, uid: str = PERSON_UID) -> pii.EntityRead:
    with opened(root) as store:
        read = pii.read_entity(
            store, load_config(root), uid, reader=store.content_reader(), surface_class="pii",
            include_excluded=True,
        )  # fmt: skip
    assert read is not None
    return read


# --- the five, in the three folds ---


@pytest.mark.parametrize("how", FOLDS)
def test_a_fold_carries_all_a_record_says(root: Path, how: str) -> None:
    meta, body = fold(root, how, GENERATED + "\nBy hand.\n", name="Kit Ash", **ALL)
    assert meta["do_not_email"] == MARK and meta["role"] == "chair"
    assert meta["sections"] == SECTIONS
    assert "By hand." in body and "Contact record for a value" not in body
    whose = PERSON_UID if how == "two-of-one-person" else OTHER
    assert f"## From the contact record of {whose}, folded on 20" in body and "kit.md" not in body
    assert "name" not in meta and "valid_until" not in meta
    read = answer(root)
    assert (read.do_not_email.marked, read.do_not_email.reason) == (True, "asked us")
    assert read.do_not_email.observed_at == "2024-01-02"
    closed = dict(zip(read.contact["emails"], read.validity["emails"], strict=True))
    assert closed[KIT].closed and closed[KIT].reason == "550"
    assert read.sections == SECTIONS


@pytest.mark.parametrize("how", FOLDS)
def test_a_record_that_says_nothing_more_adds_nothing(root: Path, how: str) -> None:
    meta, body = fold(root, how, GENERATED)
    assert set(meta) <= {"uid", "pii", "emails", "field_sources"}
    assert "## From" not in body


def test_a_mark_on_the_record_that_stays_stays(root: Path) -> None:
    keep = record(root, "ada.md", PERSON_UID, emails=[ADA], do_not_email=MARK, role="author")
    record(root, "kit.md", OTHER, emails=[KIT], do_not_email={"value": True, "reason": "spam"})
    run_fold(root)
    meta, body = parse_frontmatter(keep.read_text(encoding="utf-8"))
    assert meta["do_not_email"] == MARK and "reason: spam" in body


def test_what_has_no_place_goes_below_the_fields(root: Path) -> None:
    mine = {"role": "author", "sections": {"notes": {"first": 1}}, "tags": ["a"]}
    keep = record(root, "ada.md", PERSON_UID, "Hers.\n", emails=[ADA], **mine)
    more = {"role": "chair", "sections": {"notes": {"first": 2, "second": 3}}, "tags": ["b"]}
    record(root, "kit.md", OTHER, emails=[KIT], **more)
    run_fold(root)
    meta, body = parse_frontmatter(keep.read_text(encoding="utf-8"))
    assert meta["role"] == "author" and meta["tags"] == ["a", "b"]
    assert meta["sections"] == {"notes": {"first": 1, "second": 3}}
    assert body.strip().startswith("Hers.") and "role: chair" in body and "first: 2" in body


def test_an_address_that_either_record_ends_is_ended(root: Path) -> None:
    still = [{"identifier": KIT, "valid_until": None}]
    keep = record(root, "ada.md", PERSON_UID, emails=[KIT], identifier_validity=still)
    ended = [{"identifier": KIT, "valid_until": "2020-01-01"}]
    record(root, "kit.md", OTHER, emails=[KIT], identifier_validity=ended)
    run_fold(root)
    meta, _ = parse_frontmatter(keep.read_text(encoding="utf-8"))
    assert meta["identifier_validity"] == ended


@pytest.mark.parametrize("at_top", [True, False])
@pytest.mark.parametrize(
    ("mine", "other", "stays"),
    [
        ("2020-01-01", "2021-01-01", "2020-01-01"),
        ("2099-01-01", "2020-01-01", "2020-01-01"),
        ("2020-01-01", "2099-01-01", "2020-01-01"),
        (None, "2099-01-01", "2099-01-01"),
    ],
    ids=["both-over", "only-the-other-over", "only-mine-over", "to-come"],
)
def test_of_two_ends_the_other_one_goes_below_the_fields(
    root: Path, mine: str | None, other: str, stays: str, at_top: bool
) -> None:
    has = {"identifier_validity": [{"identifier": KIT, "valid_until": mine}]} if mine else {}
    keep = record(root, "ada.md", PERSON_UID, emails=[KIT], **has)
    end = {"identifier": KIT, "valid_until": other}
    fields = end if at_top else {"identifier_validity": [end]}
    record(root, "kit.md", OTHER, emails=[KIT], **fields)
    run_fold(root)
    meta, body = parse_frontmatter(keep.read_text(encoding="utf-8"))
    assert [entry["valid_until"] for entry in meta["identifier_validity"]] == [stays]
    left = {mine, other} - {stays, None}
    assert all(date in body for date in left) and ("valid_until" in body) is bool(left)


ENDS: dict[str, dict[str, Any]] = {
    f"{date or 'null'}-{'top' if at_top else 'entry'}": (
        {"identifier": KIT, "valid_until": date}
        if at_top
        else {"identifier_validity": [{"identifier": KIT, "valid_until": date}]}
    )
    for date in ("2020-01-01", "2099-01-01", None)
    for at_top in (True, False)
} | {"none": {}}


@pytest.mark.parametrize("how", ["merge", "repair"])
@pytest.mark.parametrize("mine", ENDS.values(), ids=ENDS)
def test_an_address_closed_on_either_side_is_closed_after(
    root: Path, mine: dict[str, Any], how: str
) -> None:
    """Every pair of ends. `repair` leaves some to the owner; the reader reads both then."""
    keep, whose = f"{PERSON_UID}-ada.md", PERSON_UID if how == "repair" else OTHER
    wrong = []
    for name, other in ENDS.items():
        for path in (root / "vault").glob("*.md*"):
            path.unlink()
        record(root, keep, PERSON_UID, emails=[KIT], **mine)
        record(root, "kit.md", whose, emails=[KIT], **other)
        if how == "repair":
            argv = ["repair", "--contact-records", "--apply", "--knowledge-root", str(root)]
            assert main(argv) == 0
        else:
            run_fold(root)
        (validity,) = answer(root).validity["emails"]
        if validity.closed != ("2020-01-01" in f"{mine}{other}"):
            wrong.append(name)
    assert wrong == []


def test_the_reason_of_an_end_stays_with_its_address(root: Path) -> None:
    """At the top of the record that stays it would read as the reason of that one's end."""
    top = {"identifier": ADA, "valid_until": "2020-01-01"}
    keep = record(root, "ada.md", PERSON_UID, emails=[ADA], **top)
    more = {"identifier": KIT, "valid_until": "2021-01-01", "reason": "left the company"}
    record(root, "kit.md", OTHER, emails=[KIT], **more)
    run_fold(root)
    meta, body = parse_frontmatter(keep.read_text(encoding="utf-8"))
    assert "reason" not in meta and "left the company" not in body
    read = answer(root)
    reasons = dict(zip(read.contact["emails"], read.validity["emails"], strict=True))
    assert reasons[ADA].closed and reasons[ADA].reason is None
    assert reasons[KIT].reason == "left the company"


def test_the_end_of_an_address_no_record_lists_is_kept_as_text(root: Path) -> None:
    keep = record(root, "ada.md", PERSON_UID, emails=[ADA])
    record(root, "kit.md", OTHER, identifier=KIT, valid_until="2020-01-01")
    run_fold(root)
    meta, body = parse_frontmatter(keep.read_text(encoding="utf-8"))
    assert "identifier_validity" not in meta and KIT in body and "2020-01-01" in body


def test_the_source_of_an_owners_field_comes_along() -> None:
    absorbed = {"role": "chair", "field_sources": {"role": [{"value": "chair", "source": "a"}]}}
    merged, _, more = carry_the_rest({"uid": "u"}, "", absorbed, "")
    assert more and merged["field_sources"] == absorbed["field_sources"]


# --- once ---


def test_text_both_records_have_is_there_once(root: Path) -> None:
    keep = record(root, "ada.md", PERSON_UID, "By hand.\n", emails=[ADA])
    record(root, "kit.md", OTHER, "By hand.\n", emails=[KIT])
    run_fold(root)
    assert keep.read_text(encoding="utf-8").count("By hand.") == 1


@pytest.mark.parametrize("how", FOLDS[:2])
def test_a_fold_that_was_stopped_adds_nothing_twice(
    root: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    keep = root / "vault" / f"{PERSON_UID}.md"
    if how == "onto-a-record":
        keep = record(root, "ada.md", PERSON_UID, "Hers.\n", emails=[ADA], role="author")
    gone = record(root, "kit.md", OTHER, "By hand.\n", emails=[KIT], **ALL)

    def stop(*_: Any, **__: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(pii, "retire_contact_record", stop)
        with pytest.raises(KeyboardInterrupt):
            run_fold(root)
    halfway = keep.read_text(encoding="utf-8")
    assert "By hand." in halfway and gone.exists()
    run_fold(root)
    assert keep.read_text(encoding="utf-8") == halfway and not gone.exists()


# --- a duplicate that has more is not put away as empty ---


@pytest.mark.parametrize("field", ["do_not_email", "sections", "role", "text"])
def test_a_duplicate_with_more_than_addresses_is_folded(root: Path, field: str) -> None:
    keep = record(root, f"{PERSON_UID}-ada.md", PERSON_UID, emails=[ADA])
    more = {} if field == "text" else {field: ALL[field]}
    record(root, "copy.md", PERSON_UID, "By hand." if field == "text" else "", emails=[ADA], **more)
    argv = ["repair", "--contact-records", "--apply", "--knowledge-root", str(root)]
    assert main(argv) == 0
    meta, body = parse_frontmatter(keep.read_text(encoding="utf-8"))
    assert meta.get(field) == more.get(field) and ("By hand." in body) is (field == "text")
    assert not (root / "vault" / "copy.md").exists()


def test_an_empty_duplicate_is_put_away_and_nothing_is_written(root: Path) -> None:
    keep = record(root, f"{PERSON_UID}-ada.md", PERSON_UID, emails=[ADA])
    record(root, "copy.md", PERSON_UID, GENERATED, emails=[ADA])
    before = keep.read_bytes()
    argv = ["repair", "--contact-records", "--apply", "--knowledge-root", str(root)]
    assert main(argv) == 0
    assert keep.read_bytes() == before and not (root / "vault" / "copy.md").exists()


# --- an approved merge, and the run after it ---


def propose_merge(root: Path) -> Path:
    argv = ["decisions", "propose-fold", "--into", STAYS, "--source", GONE, "--rationale", "one"]
    assert main([*argv, "--apply", "--path", str(root)]) == 0
    return root / "wiki" / "_pending_merges.md"


def approve(root: Path, queue: Path) -> dict[str, Any]:
    with opened(root) as store:
        (proposal,) = parse_pending_merges(queue)
        return resolve_merge(queue, proposal.id, "approve", store=store)


def approve_merge(root: Path) -> None:
    done = approve(root, propose_merge(root))
    assert done["ok"] is True, done


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_an_approved_merge_keeps_the_mark_and_the_next_run_shows_it(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    record(root, "ada.md", PERSON_UID, emails=[ADA])
    record(root, "kit.md", OTHER, "By hand.\n", emails=[KIT], do_not_email=MARK)
    approve_merge(root)
    read = answer(root)
    assert read.contact == {"emails": [ADA, KIT]}
    assert (read.do_not_email.marked, read.do_not_email.reason) == (True, "asked us")
    compile_store(root, Model({}), monkeypatch, batch=batch)
    meta, _ = parse_frontmatter((root / "wiki" / STAYS).read_text(encoding="utf-8"))
    assert meta["do_not_email"] is True
    text = (root / "vault" / "ada.md").read_text(encoding="utf-8")
    assert text.count("By hand.") == 1


def test_a_record_named_after_the_person_without_a_uid_is_folded_too(root: Path) -> None:
    keep = record(root, "ada.md", PERSON_UID, emails=[ADA])
    gone = root / "vault" / f"{OTHER}.md"
    fields = {"pii": True, "emails": [KIT], "do_not_email": MARK}
    gone.write_text(render_frontmatter(fields) + "\nBy hand.\n", encoding="utf-8")
    approve_merge(root)
    assert answer(root).do_not_email.marked and answer(root).contact == {"emails": [ADA, KIT]}
    body = keep.read_text(encoding="utf-8")
    assert f"contact record of {OTHER}, " in body and "By hand." in body and not gone.exists()


CANNOT = {
    "broken": f"---\nuid: {OTHER}\ndo_not_email: true\nname: [Kit\n---\n".encode(),
    "not-text": f"---\nuid: {OTHER}\n---\n".encode("utf-16"),
}


@pytest.mark.parametrize("what", ["broken", "not-text", NO_PERMISSION])
def test_an_approval_is_refused_when_a_record_cannot_be_read(
    root: Path, caplog: pytest.LogCaptureFixture, what: str
) -> None:
    record(root, "ada.md", PERSON_UID, emails=[ADA])
    bad = root / "vault" / "kit-home-example-com.md"
    bad.write_bytes(CANNOT.get(what, b"x"))
    if what == "no-permission":
        bad.chmod(0)

    def tree() -> dict[Path, bytes]:
        files = [p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts and p != bad]
        return {p: p.read_bytes() for p in files}

    queue = propose_merge(root)
    before = tree()
    done = approve(root, queue)
    assert done["ok"] is False and done["error_code"] == "contact_record_unreadable"
    assert "then approve again" in done["message"]
    assert "kit-home" not in str(done) and "kit-home-example-com.md" in caplog.text
    folder = f"1 file(s) in {(root / 'vault').resolve()} cannot be opened (Permission denied)"
    assert (folder in done["message"]) is (what == "no-permission")
    token = REMOTE_CALL.set(True)
    try:
        assert str(root) not in approve(root, queue)["message"]
    finally:
        REMOTE_CALL.reset(token)
    assert tree() == before


@pytest.mark.parametrize("what", ["broken", "not-text"])
def test_a_record_of_somebody_else_that_cannot_be_read_stops_no_merge(
    root: Path, what: str
) -> None:
    record(root, "ada.md", PERSON_UID, emails=[ADA])
    record(root, "kit.md", OTHER, emails=[KIT], do_not_email=MARK)
    encoding = "utf-16" if what == "not-text" else "utf-8"
    (root / "vault" / "bad.md").write_bytes("---\nuid: aaaa0009\nx: [\n---\n".encode(encoding))
    assert approve(root, propose_merge(root))["ok"] is True
    text = (root / "vault" / "ada.md").read_text(encoding="utf-8")
    assert "asked us" in text and not (root / "vault" / "kit.md").exists()


@pytest.mark.parametrize("what", ["hers", "somebody-elses", "not-text", NO_PERMISSION])
def test_two_pages_of_one_person_and_a_record_that_cannot_be_read(root: Path, what: str) -> None:
    from athenaeum.dedupe import find_duplicate_persons, merge_duplicate_persons

    for name in (STAYS, GONE):
        path = root / "wiki" / name
        link = "type: person\nlinkedin_url: https://www.linkedin.com/in/ada-quill"
        path.write_text(path.read_text("utf-8").replace("type: person", link), "utf-8")
    with opened(root) as store:
        (pair,) = find_duplicate_persons(store)
        uid = pair.absorbed_uid if what == "hers" else "aaaa0009"
        encoding = "utf-16" if what == "not-text" else "utf-8"
        bad = root / "vault" / "kit.md"
        bad.write_text(f"---\nuid: {uid}\nname: [Kit\n---\n", encoding=encoding)
        if what == "no-permission":
            bad.chmod(0)
        before = [(root / "wiki" / name).read_bytes() for name in (STAYS, GONE)]
        report = merge_duplicate_persons(
            [pair], apply=True, store=store, contacts_root=root / "vault"
        )
    merged = what in ("somebody-elses", "not-text")
    assert ("cannot be read" in " ".join(report.errors)) is not merged
    assert "kit.md" not in str(report.errors)
    pages = [root / "wiki" / name for name in (STAYS, GONE)]
    assert ([p.read_bytes() if p.exists() else b"" for p in pages] == before) is not merged


# --- doctor: marks an earlier fold lost ---


def retired(root: Path, name: str, uid: str, into: str | None, **fields: Any) -> None:
    more = {"folded_into": into} if into else {}
    record(root, f"{name}.retired", uid, retired_at="2024-01-02", **more, **fields)


def row(root: Path) -> doctor.CheckResult:
    with opened(root) as store:
        return doctor.check_do_not_email_marks(load_config(root), store)


def test_doctor_names_whose_mark_an_earlier_fold_lost(root: Path) -> None:
    record(root, "ada.md", PERSON_UID, emails=[ADA, KIT])
    retired(root, "kit.md", OTHER, PERSON_UID, emails=[KIT], do_not_email=MARK)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    found = row(root)
    assert found.status == "warn" and f"Ada Quill ({PERSON_UID})" in found.detail
    assert "example.com" not in found.detail and "kit" not in found.detail
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("where", ["record", "page", "unmarked", "not-folded"])
def test_doctor_is_quiet_when_no_mark_is_missing(root: Path, where: str) -> None:
    on_record = {"do_not_email": True} if where == "record" else {}
    record(root, "ada.md", PERSON_UID, emails=[ADA, KIT], **on_record)
    if where == "page":
        path = root / "wiki" / STAYS
        text = path.read_text(encoding="utf-8").replace("type:", "do_not_email: true\ntype:")
        path.write_text(text, encoding="utf-8")
    into = None if where == "not-folded" else PERSON_UID
    marked = {} if where == "unmarked" else {"do_not_email": MARK}
    retired(root, "kit.md", OTHER, into, emails=[KIT], **marked)
    assert row(root).status == "ok"


def test_doctor_follows_a_person_who_was_merged_again(root: Path) -> None:
    record(root, "ada.md", PERSON_UID, emails=[ADA, KIT])
    retired(root, "kit.md", "aaaa0007", OTHER, emails=[KIT], do_not_email=MARK)
    retired(root, "q.md", OTHER, PERSON_UID, emails=[KIT])
    found = row(root)
    assert "1 person(s) have no do-not-email mark now" in found.detail
    assert f"Ada Quill ({PERSON_UID})" in found.detail


def test_doctor_is_quiet_after_a_fold_of_this_version(root: Path) -> None:
    fold(root, "onto-a-record", **ALL)
    assert "folded into theirs" not in row(root).detail


@pytest.mark.parametrize("marked", ["first", "copy"])
def test_doctor_follows_past_a_copy_of_the_middle_person(root: Path, marked: str) -> None:
    """`repair --contact-records` writes a person's own uid into a copy it puts away."""
    record(root, "ada.md", PERSON_UID, emails=[ADA, KIT])
    on = {marked: {"do_not_email": MARK}}
    retired(root, "a.md", "aaaa0007", OTHER, emails=[KIT], **on.get("first", {}))
    retired(root, "q.md", OTHER, PERSON_UID, emails=[KIT])
    retired(root, "z-copy.md", OTHER, OTHER, emails=[KIT], **on.get("copy", {}))
    found = row(root)
    assert found.status == "warn" and f"theirs: Ada Quill ({PERSON_UID})" in found.detail


@pytest.mark.parametrize("what", ["broken", "empty", "not-stamped", NO_PERMISSION])
def test_doctor_counts_a_retired_record_it_cannot_judge(root: Path, what: str) -> None:
    record(root, "ada.md", PERSON_UID, emails=[ADA])
    retired(root, "a.md", "aaaa0007", PERSON_UID, do_not_email=MARK)
    path = root / "vault" / "kit.md.retired"
    path.write_text({"broken": "---\nuid: [x\n---\n", "empty": ""}.get(what, "x"), "utf-8")
    if what == "not-stamped":
        record(root, "kit.md.retired", OTHER, emails=[KIT], do_not_email=MARK)
    if what == "no-permission":
        path.chmod(0)
    found = row(root)
    assert found.status == "warn" and f"Ada Quill ({PERSON_UID})" in found.detail
    assert "1 retired contact record(s) could not be judged" in found.detail
    (root / "vault" / "a.md.retired").unlink()
    assert row(root).status == "warn"


@pytest.mark.parametrize("where", ["record", "page"])
def test_doctor_leaves_out_who_the_owner_says_may_be_mailed(root: Path, where: str) -> None:
    said = {"do_not_email": False} if where == "record" else {}
    record(root, "ada.md", PERSON_UID, emails=[ADA, KIT], **said)
    if where == "page":
        path = root / "wiki" / STAYS
        text = path.read_text(encoding="utf-8").replace("type:", "do_not_email: false\ntype:")
        path.write_text(text, encoding="utf-8")
    retired(root, "kit.md", OTHER, PERSON_UID, emails=[KIT], do_not_email=MARK)
    assert row(root).status == "ok"


@pytest.mark.parametrize("what", ["not-text", NO_PERMISSION])
def test_one_record_that_cannot_be_read_hides_no_other(root: Path, what: str) -> None:
    record(root, "ada.md", PERSON_UID, emails=[ADA, KIT])
    retired(root, "kit.md", OTHER, PERSON_UID, emails=[KIT], do_not_email=MARK)
    bad = root / "vault" / "a-bad.md"
    bad.write_bytes(b"\xff\xfe\x00")
    if what == "no-permission":
        bad.chmod(0)
    found = row(root)
    assert found.status == "warn" and f"Ada Quill ({PERSON_UID})" in found.detail
    assert "1 contact record(s) cannot be read" in found.detail and "a-bad" not in found.detail
