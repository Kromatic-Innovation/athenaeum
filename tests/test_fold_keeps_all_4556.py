# SPDX-License-Identifier: Apache-2.0
"""The fold of a contact record carries all it says, not only its addresses (athenaeum#4556).

Every person, organisation and address here is invented."""

from __future__ import annotations

import subprocess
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
    assert "## From the contact record kit.md (Kit Ash, " in body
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


def approve_merge(root: Path) -> None:
    for argv in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "x"]):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", *who, *argv], cwd=root, check=True)
    argv = ["decisions", "propose-fold", "--into", STAYS, "--source", GONE, "--rationale", "one"]
    assert main([*argv, "--apply", "--path", str(root)]) == 0
    queue = root / "wiki" / "_pending_merges.md"
    with opened(root) as store:
        (proposal,) = parse_pending_merges(queue)
        done = resolve_merge(queue, proposal.id, "approve", store=store)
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
