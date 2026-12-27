# SPDX-License-Identifier: Apache-2.0
"""``dedupe persons``: per-account Google ids, the name check, and a merge that loses nothing.

athenaeum#4427. The merge half is here because the finder now reports many more pairs:
what the merge drops, it drops for good, since the absorbed page is deleted.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.dedupe import (
    DuplicatePair,
    MergeRefused,
    _merge_meta,
    compare_person_names,
    find_duplicate_persons,
    merge_duplicate_persons,
    pairs_from_yaml,
    pairs_to_yaml,
)
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import facade_for

WORK, HOME = "google_contact_work", "google_contact_home"
ONE, TWO = "aaaa1111", "bbbb2222"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    store = tmp_path / "store"
    (store / "wiki").mkdir(parents=True)
    return store


def _page(root: Path, uid: str, name: str, body: str = "", **meta: Any) -> Path:
    path = root / "wiki" / f"{uid}-{name.split()[0].lower()}.md"
    front = {"uid": uid, "type": "person", "name": name, **meta}
    path.write_text(render_frontmatter(front) + f"\n{body or 'Notes on ' + uid}\n", "utf-8")
    return path


def _find(root: Path, **kwargs: Any) -> list[DuplicatePair]:
    return find_duplicate_persons(facade_for(root), **kwargs)


def _apply(root: Path, pairs: list[DuplicatePair], **kwargs: Any) -> Any:
    return merge_duplicate_persons(pairs, apply=True, store=facade_for(root), **kwargs)


def _merged(root: Path, a: dict, b: dict, **kwargs: Any) -> tuple[dict, str]:
    """Merge a page holding *b* into a page holding *a*, both named alike."""
    first, second = _page(root, ONE, "Ada Stone", **a), _page(root, TWO, "Ada B Stone", **b)
    pair = DuplicatePair(ONE, TWO, "apollo_id", "HIGH", str(first), str(second))
    report = _apply(root, [pair], **kwargs)
    assert (report.merged, report.errors) == (1, [])
    assert not second.exists()
    return parse_frontmatter(first.read_text("utf-8"))


def _cli(root: Path, *argv: str) -> int:
    from athenaeum.cli import main

    wiki = ["--knowledge-root", str(root), "--wiki-root", str(root / "wiki")]
    return main(["dedupe", "persons", *argv, *wiki])


def _configure(root: Path, *keys: str) -> None:
    text = yaml.safe_dump({"dedupe": {"google_contact_keys": list(keys)}})
    (root / "athenaeum.yaml").write_text(text, "utf-8")


class TestFinder:
    def test_find_reports_an_id_shared_under_a_configured_key_only(self, root: Path) -> None:
        _configure(root, WORK)
        _page(root, ONE, "Ada Stone", **{WORK: "people/c1"})
        _page(root, TWO, "Ada B Stone", **{WORK: "people/c1"})
        out = root.parent / "pairs.yaml"
        assert _cli(root, "--find", "--out", str(out)) == 0
        (pair,) = pairs_from_yaml(out.read_text("utf-8"))
        assert (pair.match_signal, pair.confidence) == (WORK, "HIGH")
        assert _find(root) == []  # the setting is what found it

    @pytest.mark.parametrize("other", [HOME, "google_contact"])
    def test_one_id_under_two_different_keys_is_no_match(self, root: Path, other: str) -> None:
        _page(root, ONE, "Ada Stone", **{WORK: "people/c1"})
        _page(root, TWO, "Ada B Stone", **{other: "people/c1"})
        assert _find(root, google_contact_keys=[WORK, HOME]) == []

    def test_no_word_in_common_is_a_possible_wrong_id_that_apply_leaves(
        self, root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _configure(root, WORK)
        pages = [
            _page(root, ONE, "David Lee", **{WORK: "people/c1"}),
            _page(root, TWO, "Carl Wirth", **{WORK: "people/c1"}),
        ]
        before = [p.read_bytes() for p in pages]
        out = root.parent / "pairs.yaml"
        assert _cli(root, "--find", "--out", str(out)) == 0
        assert "WRONG_ID: 1 " in capsys.readouterr().err
        (pair,) = pairs_from_yaml(out.read_text("utf-8"))
        assert pair.confidence == "WRONG_ID"
        # Neither the report as written, nor one a person marked approved, merges it.
        for approved in (False, True):
            pair.approved = approved
            out.write_text(pairs_to_yaml([pair]), "utf-8")
            assert _cli(root, "--apply", "--from", str(out)) == 0
            assert "possible_wrong_id=1" in capsys.readouterr().out
            assert [p.read_bytes() for p in pages] == before

    def test_names_that_differ_in_form_only_are_high(self, root: Path) -> None:
        for n, (a, b) in enumerate(
            [
                ("Zoë Müller", "Zoe Muller"),
                ("Ada Stone", "Ada B. Stone"),
                ("Ada Stone", "Dr. Ada Stone, PhD"),
                ("Ada Stone", "Stone, Ada"),
            ]
        ):
            _page(root, f"aaaa000{n}", a, **{WORK: f"people/c{n}"})
            _page(root, f"bbbb000{n}", b, **{WORK: f"people/c{n}"})
        pairs = [p for p in _find(root, google_contact_keys=[WORK]) if p.match_signal == WORK]
        assert len(pairs) == 4
        assert {p.confidence for p in pairs} == {"HIGH"}

    def test_without_extra_keys_only_the_name_check_is_new(self, root: Path) -> None:
        _page(root, "a0000001", "Ada Stone", google_contact="people/c1", **{WORK: "people/c9"})
        _page(root, "a0000002", "Ada B Stone", google_contact="people/c1")
        _page(root, "b0000001", "Beto Flores", apollo_id="x")
        _page(root, "b0000002", "Adalberto Flores R", apollo_id="x")
        _page(root, "c0000001", "Carl Wirth", linkedin_url="https://linkedin.com/in/w")
        _page(root, "c0000002", "David Lee", linkedin_url="https://linkedin.com/in/w")
        _page(root, "d0000001", "Jesse", **{WORK: "people/c9"})
        assert [(p.match_signal, p.confidence) for p in _find(root)] == [
            ("google_contact", "HIGH"),
            ("apollo_id", "REVIEW"),
            ("linkedin_url", "WRONG_ID"),
        ]

    def test_find_names_the_unlisted_google_fields_it_saw(
        self, root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _configure(root, WORK)
        _page(root, ONE, "Ada Stone", **{WORK: "people/c1", HOME: "people/c2"})
        _page(root, TWO, "Carl Wirth", google_contact="people/c3", **{HOME: ""})
        assert _cli(root, "--find") == 0
        captured = capsys.readouterr()
        assert f"1 person page(s) carry {HOME}" in captured.err
        assert WORK not in captured.err and "people/" not in captured.err
        assert yaml.safe_load(captured.out) == []  # stdout is still the report

    def test_a_name_that_fits_two_people_is_not_merged_into_either(self, root: Path) -> None:
        for uid, name in ((ONE, "Ada S"), (TWO, "Ada Stone"), ("cccc3333", "Ada Swift")):
            _page(root, uid, name, google_contact="people/c1")
        pairs = _find(root)
        assert [p.confidence for p in pairs] == ["REVIEW"] * 3
        assert _apply(root, pairs).merged == 0

    def test_an_outlier_does_not_hold_back_the_pair_that_agrees(self, root: Path) -> None:
        for uid, name in ((ONE, "Ada Stone"), (TWO, "Ada B Stone"), ("cccc3333", "Carl Wirth")):
            _page(root, uid, name, google_contact="people/c1")
        pairs = _find(root)
        assert [p.confidence for p in pairs] == ["HIGH", "WRONG_ID", "WRONG_ID"]
        assert _apply(root, pairs).merged == 1

    def test_a_folded_page_is_not_a_person_to_merge_with(self, root: Path) -> None:
        _page(root, ONE, "Ada Stone", google_contact="people/c1", status="folded")
        _page(root, TWO, "Ada Stone", google_contact="people/c1")
        assert _find(root) == []

    def test_the_owners_id_on_a_strangers_page_does_not_bind_it(self, root: Path) -> None:
        owner = {"uid": ONE, "google_contact": "people/c1", "aliases": ["Ada Stone"]}
        _page(root, ONE, "Ada Stone")
        _page(root, TWO, "Carl Wirth", google_contact="people/c1")
        (pair,) = _find(root, owner=owner)
        assert (pair.match_signal, pair.confidence) == ("owner_google_contact", "WRONG_ID")

    def test_the_owner_page_is_never_the_absorbed_one(self, root: Path) -> None:
        _page(root, ONE, "Ada Stone", **{WORK: "people/c1"})
        _page(root, TWO, "Ada S", warm_score=9, apollo_id="x", **{WORK: "people/c1"})
        (pair,) = _find(root, owner={"uid": ONE}, google_contact_keys=[WORK])
        assert pair.canonical_uid == ONE


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("Kurt Falkenstein", "Kurt Sunship Falkenstein", "HIGH"),
        ("Adam S", "Adam Shatzkamer", "HIGH"),
        ("ArjunDev Arora", "Arjun Dev Arora", "HIGH"),
        ("Arora, ArjunDev", "Arjun Dev Arora", "HIGH"),
        ("Søren Łukasz", "Soren Lukasz", "HIGH"),
        ("Işıl Groß", "Isil Gross", "HIGH"),
        ("Ada O’Stone 🚀", "Ada OStone", "HIGH"),
        ("Ada Stone Ph. D.", "Stone Ada MBA", "HIGH"),
        ("Jack Ma", "Ma Jack", "HIGH"),
        ("Chris Lange", "Christoph Lange", "REVIEW"),
        ("Beto Flores", "Adalberto Flores R", "REVIEW"),
        ("Jesse", "Jesse Levey", "REVIEW"),
        ("Jack Ma", "Jack", "REVIEW"),
        ("Adam A", "Adam Stone", "REVIEW"),  # the A is not the Adam already matched
        ("Ada de la Cruz", "Beto de la Vega", "REVIEW"),
        ("Ada Stone MBA", "Carl Stone MBA", "REVIEW"),
        ("A. S.", "Ada Stone", "REVIEW"),
        ("ada@example.com", "carl@example.com", "REVIEW"),
        ("🚀", "✨", "REVIEW"),
        ("David Lee", "Carl Wirth", "WRONG_ID"),
        ("David L", "Lena Wirth", "WRONG_ID"),
        ("Ada Stone", "Dana Notes", "WRONG_ID"),
        ("李 明", "李 强", "REVIEW"),  # one character is a word, not an initial
    ],
)
def test_compare_person_names(a: str, b: str, expected: str) -> None:
    assert compare_person_names(a, b) == expected
    assert compare_person_names(b, a) == expected


class TestReportAndApply:
    def _review_pair(self, root: Path) -> DuplicatePair:
        _page(root, ONE, "Chris Lange", google_contact="people/c1")
        _page(root, TWO, "Christoph Lange", google_contact="people/c1")
        (pair,) = _find(root)
        assert pair.confidence == "REVIEW"
        return pair

    def test_a_review_pair_is_merged_only_once_a_person_approves_it(self, root: Path) -> None:
        text = pairs_to_yaml([self._review_pair(root)])
        report = _apply(root, pairs_from_yaml(text))
        assert (report.merged, len(report.needs_review)) == (0, 1)
        # The edit the comment at the top of the report describes.
        head, sep, items = text.partition("- canonical_uid")
        approved = head + sep + items.replace("approved: false", "approved: true")
        assert _apply(root, pairs_from_yaml(approved)).merged == 1

    def test_raising_the_confidence_by_hand_is_not_an_approval(self, root: Path) -> None:
        pair = self._review_pair(root)
        pair.confidence = "HIGH"
        assert _apply(root, [pair]).merged == 0

    @pytest.mark.parametrize(
        ("other", "merged"), [("Ada B Stone", 1), ("Ada", 0), ("Carl Wirth", 0)]
    )
    def test_an_old_report_loads_and_its_names_are_checked(
        self, root: Path, other: str, merged: int
    ) -> None:
        a, b = _page(root, ONE, "Ada Stone"), _page(root, TWO, other)
        old = (
            f"- canonical_uid: {ONE}\n  absorbed_uid: {TWO}\n  match_signal: google_contact\n"
            f"  confidence: HIGH\n  canonical_path: {a}\n  absorbed_path: {b}\n"
        )
        assert _apply(root, pairs_from_yaml(old)).merged == merged
        assert b.exists() is not bool(merged)

    def test_an_old_report_cannot_join_two_people_through_a_third_page(self, root: Path) -> None:
        paths = {
            uid: str(_page(root, uid, name))
            for uid, name in ((ONE, "Ada S"), (TWO, "Ada Stone"), ("cccc3333", "Ada Swift"))
        }
        pairs = [
            DuplicatePair(ONE, uid, "google_contact", "HIGH", paths[ONE], paths[uid])
            for uid in (TWO, "cccc3333")
        ]
        report = _apply(root, pairs)
        assert (report.merged, len(report.needs_review)) == (0, 2)
        pairs[0].approved = True
        assert _apply(root, pairs).merged == 1

    @pytest.mark.parametrize("folded", [ONE, TWO])
    def test_a_page_folded_since_the_report_is_left_alone(self, root: Path, folded: str) -> None:
        pages = [
            _page(root, uid, "Ada Stone", **({"status": "folded"} if uid == folded else {}))
            for uid in (ONE, TWO)
        ]
        before = [p.read_bytes() for p in pages]
        report = _apply(
            root, [DuplicatePair(ONE, TWO, "name_exact", "HIGH", *map(str, pages))]
        )
        assert (report.merged, len(report.errors)) == (0, 1)
        assert [p.read_bytes() for p in pages] == before

    def test_approved_must_be_a_yes_or_no(self) -> None:
        with pytest.raises(ValueError, match="approved must be true or false"):
            pairs_from_yaml(
                "- {canonical_uid: a, absorbed_uid: b, match_signal: x, approved: 'false'}"
            )

    def test_the_report_round_trips_and_high_pairs_carry_no_approval(self) -> None:
        pairs = [
            DuplicatePair("a", "b", "x", canonical_name="Ada Stone"),
            DuplicatePair("c", "d", "x", "REVIEW", approved=True),
            DuplicatePair("e", "f", "x", "WRONG_ID"),
        ]
        text = pairs_to_yaml(pairs)
        assert pairs_from_yaml(text) == pairs
        assert ["approved" in item for item in yaml.safe_load(text)] == [False, True, False]


class TestMergeKeeps:
    @pytest.mark.parametrize(
        ("a", "b", "expected"),
        [
            ("internal", "personal", "personal"),
            ("personal", "open", "personal"),
            ("confidential", "internal", "confidential"),
            (None, "confidential", "confidential"),
            ("open", None, None),
            (None, "open", None),
        ],
    )
    def test_the_more_restrictive_access(
        self, root: Path, a: str | None, b: str | None, expected: str | None
    ) -> None:
        def meta(level: str | None) -> dict:
            return {"access": level} if level else {}

        assert _merged(root, meta(a), meta(b))[0].get("access") == expected

    def test_an_access_value_it_cannot_rank_stops_that_pair_only(self, root: Path) -> None:
        a = _page(root, ONE, "Ada Stone", access="internal")
        b = _page(root, TWO, "Ada B Stone", access="board")
        c = _page(root, "cccc3333", "Carl Wirth")
        d = _page(root, "dddd4444", "Carl W")
        report = _apply(
            root,
            [
                DuplicatePair(ONE, TWO, "x", "HIGH", str(a), str(b)),
                DuplicatePair("cccc3333", "dddd4444", "x", "HIGH", str(c), str(d)),
            ],
        )
        assert report.merged == 1 and len(report.errors) == 1
        assert b.exists() and not d.exists()
        with pytest.raises(MergeRefused):
            _merge_meta({"access": "internal"}, {"access": ["open"]}, TWO)

    def test_only_roles_that_could_read_both_pages(self, root: Path) -> None:
        a = {"access": "internal", "audience": ["ops", "sales"]}
        b = {"access": "internal", "audience": ["sales"], "embedded": False}
        meta, _ = _merged(root, a, b)
        assert meta["audience"] == ["sales"]
        assert meta["embedded"] is False

    def test_a_public_page_does_not_widen_a_role_restricted_one(self, root: Path) -> None:
        meta, _ = _merged(
            root, {"access": "open"}, {"access": "internal", "audience": ["ops"]}
        )
        assert (meta["access"], meta["audience"]) == ("internal", ["ops"])

    def test_the_absorbed_name_as_an_alias(self, root: Path) -> None:
        meta, _ = _merged(root, {"aliases": ["Ad"]}, {"aliases": ["Addie"]})
        assert meta["aliases"] == ["Ad", "Addie", "Ada B Stone"]

    def test_both_jobs_when_they_differ(self, root: Path) -> None:
        meta, body = _merged(
            root,
            {"current_title": "Engineer", "current_company": "Acme"},
            {
                "current_title": "Director",
                "current_company": "Globex",
                "field_sources": {"current_title": "import:x"},
            },
        )
        assert (meta["current_title"], meta["current_company"]) == ("Engineer", "Acme")
        assert meta["merged_from_values"][TWO] == {
            "current_title": "Director",
            "current_company": "Globex",
            "field_sources": {"current_title": "import:x"},
        }
        # The absorbed source never said "Engineer".
        assert "current_title" not in meta.get("field_sources", {})
        assert "another current job: Director at Globex." in body

    def test_no_job_is_made_up_from_two_pages(self, root: Path) -> None:
        meta, body = _merged(
            root,
            {"current_title": "Engineer"},
            {"current_title": "Director", "current_company": "Globex"},
        )
        assert meta["current_title"] == "Engineer"
        assert "current_company" not in meta
        assert "Director at Globex" in body

    def test_a_title_and_a_company_from_two_pages_stay_apart(self, root: Path) -> None:
        meta, body = _merged(root, {"current_title": "Engineer"}, {"current_company": "Globex"})
        assert "current_company" not in meta
        assert meta["merged_from_values"][TWO] == {"current_company": "Globex"}
        assert "another current job: Globex." in body

    def test_a_source_follows_the_value_that_was_kept(self, root: Path) -> None:
        meta, _ = _merged(
            root,
            {
                "warm_score": 1,
                "do_not_email": False,
                "field_sources": {"warm_score": "import:a", "do_not_email": "import:a"},
            },
            {
                "warm_score": 5,
                "do_not_email": True,
                "field_sources": {"warm_score": "import:b", "do_not_email": "import:b"},
            },
        )
        assert (meta["warm_score"], meta["do_not_email"]) == (5, True)
        assert meta["field_sources"] == {"warm_score": "import:b", "do_not_email": "import:b"}

    def test_the_same_job_is_not_repeated(self, root: Path) -> None:
        job = {"current_title": "Engineer", "current_company": "Acme"}
        meta, body = _merged(root, job, dict(job))
        assert "merged_from_values" not in meta
        assert "another current job" not in body

    def test_fields_the_merge_has_no_rule_for(self, root: Path) -> None:
        meta, _ = _merged(
            root,
            {
                "birthplace": "Oslo",
                "phones": "+1 555 0100",
                "related": [{"uid": "cccc3333"}, {"uid": TWO}],
            },
            {
                "birthplace": "Bergen",
                "nickname": "Addie",
                "phones": ["+1 555 0199"],
                "related": [{"uid": "dddd4444"}, {"uid": ONE}],
                "valid_until": "2020-01-01",
            },
        )
        assert meta["birthplace"] == "Oslo"
        assert meta["nickname"] == "Addie"
        assert meta["phones"] == ["+1 555 0100", "+1 555 0199"]
        assert meta["related"] == [{"uid": "cccc3333"}, {"uid": "dddd4444"}]
        # The absorbed page's end date does not end the merged page.
        assert "valid_until" not in meta
        assert meta["merged_from_values"][TWO] == {
            "birthplace": "Bergen",
            "valid_until": "2020-01-01",
        }

    def test_a_differing_google_id_under_a_name_the_read_gate_covers(self, root: Path) -> None:
        from athenaeum.enumeration import is_pii_gated_field

        meta, body = _merged(
            root,
            {"google_contact": "people/c1", WORK: "people/c2"},
            {"google_contact": "people/c1", WORK: "people/c3", HOME: "people/c4"},
            google_contact_keys=[WORK],
        )
        assert meta[WORK] == "people/c2"
        assert meta["google_contact_merged_from"] == {TWO: {WORK: "people/c3", HOME: "people/c4"}}
        assert is_pii_gated_field("google_contact_merged_from")
        assert "people/c3" not in body and "merged_from_values" not in meta

    def test_the_trail_of_an_earlier_merge(self, root: Path) -> None:
        meta, _ = _merged(
            root,
            {"merged_from": ["x1"]},
            {
                "merged_from": ["x2"],
                "merged_from_sources": {"x2": "import:old"},
                "merged_from_values": {"x2": {"birthplace": "Rome"}},
            },
        )
        assert meta["merged_from"] == ["x1", "x2", TWO]
        assert meta["merged_from_sources"] == {"x2": "import:old"}
        assert meta["merged_from_values"] == {"x2": {"birthplace": "Rome"}}

    @pytest.mark.parametrize("canonical", [{}, {"do_not_email": False}])
    def test_a_do_not_email_mark(self, root: Path, canonical: dict) -> None:
        meta, _ = _merged(root, canonical, {"do_not_email": True, "do_not_email_reason": "asked"})
        assert (meta["do_not_email"], meta["do_not_email_reason"]) == (True, "asked")

    def test_the_owners_address_stays_off_every_address_field(self, root: Path) -> None:
        owner = {"uid": "eeee5555", "emails": ["owner@example.com"], "aliases": []}
        meta, _ = _merged(
            root, {}, {"alt_emails": ["owner@example.com", "ada@example.com"]}, owner=owner
        )
        assert meta["alt_emails"] == ["ada@example.com"]
        assert "owner@example.com" not in str(meta)

    def test_links_by_file_name_reach_the_merged_page(self, root: Path) -> None:
        other = root / "wiki" / "note.md"
        other.write_text(f"See [[{TWO}-ada]], [[{TWO}|Ada]], [[{TWO}-ada-2]].\n", "utf-8")
        a = root / "wiki" / f"{ONE}-ada-stone.md"
        _page(root, ONE, "Ada Stone").rename(a)
        b = _page(root, TWO, "Ada B Stone")
        _apply(root, [DuplicatePair(ONE, TWO, "x", "HIGH", str(a), str(b))])
        assert other.read_text("utf-8") == (
            f"See [[{ONE}-ada-stone]], [[{ONE}|Ada]], [[{ONE}-ada-2]].\n"
        )


def test_the_absorbed_contact_record_is_folded_and_its_opt_out_kept(tmp_path: Path) -> None:
    root, contacts = tmp_path / "store", tmp_path / "contacts"
    (root / "wiki").mkdir(parents=True)
    contacts.mkdir()
    for uid, address in ((ONE, "ada@example.org"), (TWO, "stone@example.org")):
        front: dict[str, Any] = {"uid": uid, "pii": True, "emails": [address]}
        if uid == TWO:
            front["do_not_email"] = True
        (contacts / f"{uid}-ada.md").write_text(render_frontmatter(front) + "\nRecord.\n", "utf-8")
    meta, _ = _merged(root, {}, {}, contacts_root=contacts)
    record, _ = parse_frontmatter((contacts / f"{ONE}-ada.md").read_text("utf-8"))
    assert record["emails"] == ["ada@example.org", "stone@example.org"]
    assert not (contacts / f"{TWO}-ada.md").exists()
    # The fold carries addresses only; the mark goes on the page, where it is read first.
    assert meta["do_not_email"] is True
