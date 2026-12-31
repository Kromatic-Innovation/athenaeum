# SPDX-License-Identifier: Apache-2.0
"""Every contact record of a person is read, and a do-not-email mark on any counts
(athenaeum#4550).

Every person, organisation and address here is invented."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import _cmd_query, bounce_join, doctor, identity_resolution, pii, recall_service
from athenaeum.contact_index_cache import load_with_stats
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import load_config
from tests.privacy_support import (
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    Model,
    compile_store,
    opened,
    seed,
)

NAMES = ("a-one.md", "m-two.md", "z-three.md")
ADDRESSES = [f"ada@{name}.example.com" for name in ("home", "work", "club")]
BROKEN = f"---\nuid: {PERSON_UID}\nname: [Ada\n---\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = seed(tmp_path / "k", MAPPED)
    (path / "vault").mkdir(exist_ok=True)
    return path


def record(root: Path, name: str, **meta: Any) -> Path:
    path = root / "vault" / name
    path.write_text(render_frontmatter({"pii": True, **meta}) + "\n", encoding="utf-8")
    return path


def three(root: Path, marked: str) -> None:
    mark = {"value": True, "reason": "asked us", "date": "2024-01-02"}
    for name, address in zip(NAMES, ADDRESSES, strict=True):
        more = {"do_not_email": mark} if name == marked else {}
        record(root, name, uid=PERSON_UID, emails=[address], **more)


def by_read_entity(root: Path, store: Any, **how: Any) -> Any:
    reader = store.content_reader()
    return pii.read_entity(
        store, load_config(root), PERSON_UID, reader=reader, surface_class="pii", **how
    )


def _single(root: Path, store: Any, tmp: Path) -> Any:
    return by_read_entity(root, store, include_excluded=True).do_not_email


def _withheld(root: Path, store: Any, tmp: Path) -> Any:
    return by_read_entity(root, store).do_not_email


def _indexed(root: Path, store: Any, tmp: Path) -> Any:
    index = pii.ExcludedRecordIndex(root / "vault")
    return by_read_entity(root, store, include_excluded=True, excluded_index=index).do_not_email


def _cached(root: Path, store: Any, tmp: Path) -> Any:
    for _ in range(2):  # the second one reads the file the first one wrote
        index, _stats = load_with_stats(root / "vault", tmp / "cache")
    return by_read_entity(root, store, include_excluded=True, excluded_index=index).do_not_email


def _many(root: Path, store: Any, tmp: Path) -> Any:
    reader = store.content_reader()
    ((_, read),) = pii.read_entities(
        store, load_config(root), [PERSON_UID], reader=reader, surface_class="pii"
    )
    assert read is not None
    return read.do_not_email


def _by_address(root: Path, store: Any, tmp: Path) -> Any:
    """What an adapter that sends mail asks."""
    reader = store.content_reader()
    facts = pii.read_identifier_facts(
        store, load_config(root), ADDRESSES, reader=reader, surface_class="pii"
    )
    answers = {fact.do_not_email for _, fact in facts}
    assert len(answers) == 1
    return answers.pop()


READERS: dict[str, Callable[[Path, Any, Path], Any]] = {
    "read_entity": _single,
    "withheld": _withheld,
    "index": _indexed,
    "cached-index": _cached,
    "read_entities": _many,
    "by-address": _by_address,
}


@pytest.mark.parametrize("reader", READERS.values(), ids=READERS)
@pytest.mark.parametrize("marked", NAMES)
def test_a_mark_on_any_record_counts(
    root: Path, tmp_path: Path, marked: str, reader: Callable[..., Any]
) -> None:
    three(root, marked)
    with opened(root) as store:
        state = reader(root, store, tmp_path)
    assert (state.marked, state.reason, state.observed_at) == (True, "asked us", "2024-01-02")


@pytest.mark.parametrize("reader", READERS.values(), ids=READERS)
def test_without_a_mark_nothing_is_said(
    root: Path, tmp_path: Path, reader: Callable[..., Any]
) -> None:
    three(root, "none")
    with opened(root) as store:
        assert not reader(root, store, tmp_path).marked


@pytest.mark.parametrize("reader", READERS.values(), ids=READERS)
@pytest.mark.parametrize(
    ("name", "text"),
    [("b-more.md", BROKEN), (f"{PERSON_UID}.md", "No fields at all.\n")],
    ids=["broken-fields", "named-after-her"],
)
def test_a_record_that_cannot_be_read_does_not_answer_that_mail_is_allowed(
    root: Path, tmp_path: Path, reader: Callable[..., Any], name: str, text: str
) -> None:
    three(root, "none")
    (root / "vault" / name).write_text(text, encoding="utf-8")
    with opened(root) as store:
        state = reader(root, store, tmp_path)
    assert state.marked and "cannot be read" in state.reason
    # The name of the file is made from an address: only who is given those sees it.
    assert (name in state.reason) is (reader not in (_withheld, _many))


def test_a_broken_record_of_somebody_else_changes_nothing(root: Path, tmp_path: Path) -> None:
    three(root, "none")
    (root / "vault" / "b-more.md").write_text(BROKEN.replace(PERSON_UID, "aaaa0009"), "utf-8")
    with opened(root) as store:
        assert not _single(root, store, tmp_path).marked


def test_a_record_named_after_the_person_without_a_uid_is_read(
    root: Path, tmp_path: Path
) -> None:
    record(root, f"{PERSON_UID}.md", emails=[ADDRESSES[0]], do_not_email=True)
    with opened(root) as store:
        assert _single(root, store, tmp_path).marked and _cached(root, store, tmp_path).marked


@pytest.mark.parametrize("cached", [True, False])
def test_recall_and_query_read_all_records(root: Path, tmp_path: Path, cached: bool) -> None:
    three(root, NAMES[2])
    page = root / "wiki" / PERSON_PAGE
    fields, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
    config = load_config(root)
    with opened(root) as store:
        block = recall_service._excluded_block_for_hit(
            page, fields, store=store, config=config, indexes={}, usage_classes=None,
            cache_dir=tmp_path / "cache" if cached else None,
        )  # fmt: skip
        line = _cmd_query._excluded_suffix_for_hit(
            page, fields, store=store, config=config, indexes={}, usage_classes=None
        )
        values, _ = identity_resolution._assemble_contact_values(
            store, page, fields, PERSON_UID, "person",
            config=config, with_pii=True, usage_classes=None,
        )  # fmt: skip
    assert "**do_not_email:** marked" in block
    assert all(address in block and address in line for address in ADDRESSES)
    assert [value.identifier for value in values] == ADDRESSES
    assert all(value.do_not_email.marked for value in values)


def test_all_addresses_numbers_and_marks_are_in_the_answer(root: Path) -> None:
    three(root, "none")
    bounced = {"identifier": ADDRESSES[2], "valid_until": "2020-01-01", "source": "a note"}
    record(
        root, NAMES[2], uid=PERSON_UID, emails=[ADDRESSES[2], ADDRESSES[0].upper()],
        phones=["+1 415 555 0134"], identifier_validity=[bounced],
        contact_classification=[{"identifier": ADDRESSES[2], "usage_class": "observed"}],
        sections={"notes": {"second": 2}},
    )  # fmt: skip
    record(root, NAMES[0], uid=PERSON_UID, emails=[ADDRESSES[0]], sections={"notes": {"first": 1}})
    with opened(root) as store:
        read = by_read_entity(root, store, include_excluded=True)
        page = bounce_join.deliverability_for_page(root / "wiki" / PERSON_PAGE, root / "vault")
    assert read.contact == {"emails": ADDRESSES, "phones": ["+1 415 555 0134"]}
    assert [v.closed for v in read.validity["emails"]] == [False, False, True]
    assert read.classifications["emails"][2].usage_class == "observed"
    assert read.sections == {"notes": {"first": 1, "second": 2}}
    assert [(d.identifier, d.hard_bounced) for d in page] == [
        (address, address == ADDRESSES[2]) for address in ADDRESSES
    ]


def test_an_address_closed_on_one_record_is_closed(root: Path) -> None:
    def entry(until: str | None) -> list[dict[str, Any]]:
        return [{"identifier": ADDRESSES[0], "valid_until": until}]

    record(root, NAMES[0], uid=PERSON_UID, emails=ADDRESSES[:1], identifier_validity=entry(None))
    closed = entry("2020-01-01")
    record(root, NAMES[1], uid=PERSON_UID, emails=ADDRESSES[:1], identifier_validity=closed)
    with opened(root) as store:
        read = by_read_entity(root, store, include_excluded=True)
        joined = bounce_join.join_identifier(root / "vault", store, ADDRESSES[0])
    assert read.contact == {"emails": ADDRESSES[:1]} and joined.pii_marked
    assert [v.closed for v in read.validity["emails"]] == [True]


def test_many_reads_scan_the_folder_once(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    three(root, NAMES[2])
    scans: list[Path] = []
    real = pii.iter_contact_records
    monkeypatch.setattr(pii, "iter_contact_records", lambda r: scans.append(r) or real(r))
    with opened(root) as store:
        reader = store.content_reader()
        uids = [PERSON_UID] * 50
        found = list(
            pii.read_entities(store, load_config(root), uids, reader=reader, surface_class="pii")
        )
    assert len(found) == 50 and len(scans) == 1


def test_a_run_puts_a_mark_of_any_record_on_the_page(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    three(root, NAMES[2])
    compile_store(root, Model({}), monkeypatch)
    meta, _ = parse_frontmatter((root / "wiki" / PERSON_PAGE).read_text(encoding="utf-8"))
    assert meta["do_not_email"] is True


def test_doctor_names_whose_mark_was_not_seen(root: Path) -> None:
    def row() -> doctor.CheckResult:
        with opened(root) as store:
            return doctor.check_do_not_email_marks(load_config(root), store)

    three(root, NAMES[0])  # earlier versions looked at the first record
    assert row().status == "ok"
    three(root, NAMES[2])
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    found = row()
    assert found.status == "warn" and "1 person(s)" in found.detail
    assert f"Ada Quill ({PERSON_UID})" in found.detail and "example.com" not in found.detail
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    page = root / "wiki" / PERSON_PAGE
    text = page.read_text(encoding="utf-8").replace("type:", "do_not_email: true\ntype:")
    page.write_text(text, encoding="utf-8")
    assert row().status == "ok"
