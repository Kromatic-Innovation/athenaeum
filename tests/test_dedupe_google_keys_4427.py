# SPDX-License-Identifier: Apache-2.0
"""``dedupe persons``: per-account Google ids, the name check, and a merge that loses nothing.

athenaeum#4427. The merge half is here because the finder now reports many more pairs:
what the merge drops, it drops for good, since the absorbed page is deleted.
"""

from __future__ import annotations

import subprocess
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
    a, b = {"apollo_id": "z", **a}, {"apollo_id": "z", **b}
    first, second = _page(root, ONE, "Ada Stone", **a), _page(root, TWO, "Ada B Stone", **b)
    pair = DuplicatePair(ONE, TWO, "apollo_id", "HIGH", str(first), str(second))
    report = _apply(root, [pair], **kwargs)
    assert (report.merged, report.errors) == (1, [])
    assert not second.exists()
    return parse_frontmatter(first.read_text("utf-8"))


def _differing(meta: dict) -> list[str]:
    return meta["merged_from_differing"][TWO]["fields"]


def _cli(root: Path, *argv: str) -> int:
    from athenaeum.cli import main

    wiki = ["--knowledge-root", str(root), "--wiki-root", str(root / "wiki")]
    return main(["dedupe", "persons", *argv, *wiki])


def _git(root: Path, *argv: str) -> None:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *who, *argv], cwd=root, check=True, capture_output=True)


def _commit(root: Path) -> None:
    if not (root / ".git").exists():
        _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", "store")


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
        _commit(root)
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
        ("J Smith", "Jane Smith", "HIGH"),
        ("J.R. Smith", "John Robert Smith", "HIGH"),
        ("JR Smith", "J.R. Smith", "HIGH"),
        ("M.D. Jones", "Mary Dana Jones", "HIGH"),
        ("Ada Stone, M.D.", "Ada B. Stone", "HIGH"),
        ("Zoë Mueller", "Zoe Müller", "HIGH"),
        ("Juergen Stone", "Jurgen Stone", "HIGH"),
        ("Ada Stone / Consulting", "Ada Stone", "HIGH"),
        ("Ada Stone, CSM", "Ada Stone", "HIGH"),
        ("Stone, Ada B.", "Ada Stone", "HIGH"),
        ("Ada Stone (she/her)", "Ada Stone", "HIGH"),
        ("Ada Stone, CFA/MBA", "Ada B Stone", "HIGH"),
        ("Ada Stone & Associates", "Ada Stone", "HIGH"),
        ("Juan Ortega y Gasset", "Juan Ortega y Gasset", "HIGH"),
        ("John E Smith", "John Smith", "HIGH"),
        ("Ada Stone 1\ufe0f\u20e3", "Ada B Stone", "HIGH"),
        # One word after a joiner may be a second person.
        ("Ada Stone & Carl", "Ada Stone", "REVIEW"),
        ("Ada Stone + Carl", "Ada B Stone", "REVIEW"),
        ("Ada Stone y Carl", "Ada Stone", "REVIEW"),
        ("Ada Stone e Carl", "Ada Stone", "REVIEW"),
        ("Ada Stone et Carl", "Ada Stone", "REVIEW"),
        ("Ada Stone and Carl", "Ada Stone", "REVIEW"),
        ("Ada Stone (& Carl)", "Ada Stone", "REVIEW"),
        ("Ada Stone (and Carl)", "Ada Stone", "REVIEW"),
        ("Ada Stone / Carl", "Ada Stone", "REVIEW"),
        ("Ada Stone, Carl", "Ada Stone", "REVIEW"),
        ("Ada Stone / Acme", "Ada Stone", "REVIEW"),
        ("Jane Smith", "Jane Smith Foundation", "REVIEW"),
        ("John Smith, Jr.", "John Smith", "REVIEW"),
        # Something beside the name tells the two apart.
        ("John Smith", "John Smith Jr", "REVIEW"),
        ("John Smith 1", "John Smith 2", "REVIEW"),
        ("Acme Corp", "Acme Corp Support", "REVIEW"),
        ("Maria Garcia", "Juan y Maria Garcia", "REVIEW"),
        ("Maria Garcia", "Maria y Juan Garcia", "REVIEW"),
        ("Marie Dubois", "Jean et Marie Dubois", "REVIEW"),
        ("Ada Rossi", "Bruno e Ada Rossi", "REVIEW"),
        ("Jane Smith", "John, Jane Smith", "REVIEW"),
        ("Ada Stone / Carl Wirth", "Ada Stone", "REVIEW"),
        ("Manuel Stone", "Manul Stone", "REVIEW"),
        ("JR Smith", "MD Smith", "REVIEW"),
        # A word nothing accounts for on both sides, or an initial that hides one.
        ("John Smith", "Mary J. Smith", "REVIEW"),
        ("John A Smith", "Mary A Smith", "REVIEW"),
        ("John A. Smith", "John B. Smith", "REVIEW"),
        ("Maria Garcia Lopez", "Juan Garcia Lopez", "REVIEW"),
        ("Nguyen Thi An", "Nguyen Thi Binh", "REVIEW"),
        ("Acme Corp Sales", "Acme Corp Support", "REVIEW"),
        ("John Smith Sr", "John Smith, Jr.", "REVIEW"),
        ("Chris Wu (Acme)", "Chris Wu (Beta)", "REVIEW"),
        ("Ada Stone & Carl Stone", "Ada Stone", "REVIEW"),
        ("सीता", "सेतु", "WRONG_ID"),  # they differ in vowel signs only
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
        a = _page(root, ONE, "Ada Stone", google_contact="people/c1")
        b = _page(root, TWO, other, google_contact="people/c1")
        old = (
            f"- canonical_uid: {ONE}\n  absorbed_uid: {TWO}\n  match_signal: google_contact\n"
            f"  confidence: HIGH\n  canonical_path: {a}\n  absorbed_path: {b}\n"
        )
        assert _apply(root, pairs_from_yaml(old)).merged == merged
        assert b.exists() is not bool(merged)

    def test_an_old_report_cannot_join_two_people_through_a_third_page(self, root: Path) -> None:
        paths = {
            uid: str(_page(root, uid, name, google_contact="people/c1"))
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


class TestRecheck:
    """What a report says is checked against the pages as they are."""

    def _pair(self, root: Path, a: str = "Ada Stone", b: str = "Ada B Stone") -> DuplicatePair:
        _page(root, ONE, a, google_contact="people/c1")
        _page(root, TWO, b, google_contact="people/c1")
        (pair,) = _find(root)
        return pair

    def test_the_report_records_both_names(self, root: Path) -> None:
        (item,) = yaml.safe_load(pairs_to_yaml([self._pair(root)]))
        assert {item["canonical_name"], item["absorbed_name"]} == {"Ada Stone", "Ada B Stone"}

    def test_an_id_corrected_since_the_report(self, root: Path) -> None:
        pair = self._pair(root)
        other = _page(root, TWO, "Ada B Stone", google_contact="people/c2")
        report = _apply(root, [pair])
        assert (report.merged, len(report.stale)) == (0, 1)
        assert other.exists()

    def test_a_file_that_holds_another_page_now(self, root: Path) -> None:
        pair = self._pair(root)
        path = Path(pair.absorbed_path)
        path.write_text(path.read_text("utf-8").replace(pair.absorbed_uid, "cccc3333"), "utf-8")
        report = _apply(root, [pair])
        assert (report.merged, len(report.stale)) == (0, 1)
        assert path.exists()

    def test_a_pair_renamed_apart_is_not_merged_even_when_approved(self, root: Path) -> None:
        pair = self._pair(root, "Chris Lange", "Christoph Lange")
        assert pair.confidence == "REVIEW"
        pair.approved = True
        path = Path(pair.absorbed_path)
        path.write_text(path.read_text("utf-8").replace(pair.absorbed_name, "Dana Wirth"), "utf-8")
        report = _apply(root, [pair])
        assert (report.merged, len(report.possible_wrong_ids)) == (0, 1)

    def test_names_an_earlier_merge_left_still_count(self, root: Path) -> None:
        _page(root, ONE, "Ada S", google_contact="people/c1", warm_score=9)
        _page(root, TWO, "Ada Stone", google_contact="people/c1")
        assert _apply(root, _find(root)).merged == 1
        _page(root, "cccc3333", "Ada Swift", google_contact="people/c1")
        (pair,) = _find(root)
        assert pair.confidence == "REVIEW"
        pair.confidence = "HIGH"
        assert _apply(root, [pair]).merged == 0

    def test_an_old_report_applied_twice(self, root: Path) -> None:
        paths = {
            uid: str(_page(root, uid, name, google_contact="people/c1"))
            for uid, name in ((ONE, "Ada S"), (TWO, "Ada Stone"), ("cccc3333", "Ada Swift"))
        }
        pairs = [
            DuplicatePair(ONE, uid, "google_contact", "HIGH", paths[ONE], paths[uid])
            for uid in (TWO, "cccc3333")
        ]
        pairs[0].approved = True
        assert [_apply(root, pairs).merged for _ in range(2)] == [1, 0]

    def test_an_alias_that_is_no_form_of_the_name_does_not_count(self, root: Path) -> None:
        _page(root, ONE, "Ada Stone", google_contact="c", aliases=["Ada Miller", "addie"])
        _page(root, TWO, "Ada Stone", google_contact="c")
        assert [p.confidence for p in _find(root)] == ["HIGH"]

    @pytest.mark.parametrize("field", ["linkedin_url", "google_contact", WORK, "apollo_id"])
    def test_one_name_with_conflicting_ids(self, root: Path, field: str) -> None:
        _page(root, ONE, "Ada Stone", **{field: "https://x.example/1"})
        _page(root, TWO, "Ada Stone", **{field: "https://x.example/2"})
        (pair,) = _find(root, google_contact_keys=[WORK])
        assert (pair.match_signal, pair.confidence) == ("name_exact", "REVIEW")
        pair.confidence = "HIGH"
        assert _apply(root, [pair], google_contact_keys=[WORK]).merged == 0

    def test_one_name_with_ids_in_different_fields(self, root: Path) -> None:
        _page(root, ONE, "Ada Stone", google_contact="people/c1")
        _page(root, TWO, "Ada Stone", **{WORK: "people/c2"})
        assert [p.confidence for p in _find(root, google_contact_keys=[WORK])] == ["HIGH"]


    @pytest.mark.parametrize(
        ("a", "b", "confidence"),
        [
            ({"current_company": "Acme"}, {"current_company": "Globex"}, "REVIEW"),
            ({"emails": ["a@x.example"]}, {"emails": ["b@y.example"]}, "REVIEW"),
            ({"google_contact_unlisted": "1"}, {"google_contact_unlisted": "2"}, "REVIEW"),
            ({"current_company": "Acme"}, {"current_company": " acme"}, "HIGH"),
            ({"emails": ["A@x.example"]}, {"alt_emails": ["a@x.example", "b@y.example"]}, "HIGH"),
            ({"current_company": "Acme"}, {"emails": ["b@y.example"]}, "HIGH"),
        ],
    )
    def test_a_name_alone_does_not_outweigh_a_contradiction(
        self, root: Path, a: dict, b: dict, confidence: str
    ) -> None:
        _page(root, ONE, "Ada Stone", **a)
        _page(root, TWO, "Ada Stone", **b)
        assert [p.confidence for p in _find(root)] == [confidence]
        # With a shared id the same differences are two jobs or addresses of one person.
        _page(root, ONE, "Ada Stone", apollo_id="z", **a)
        _page(root, TWO, "Ada Stone", apollo_id="z", **b)
        assert [p.confidence for p in _find(root)] == ["HIGH"]

    def test_the_owners_address_on_one_page_contradicts_nothing(self, root: Path) -> None:
        owner = {"uid": "eeee5555", "emails": ["owner@example.com"], "aliases": []}
        _page(root, ONE, "Ada Stone", emails=["ada@example.com"])
        _page(root, TWO, "Ada Stone", emails=["owner@example.com"])
        assert [p.confidence for p in _find(root, owner=owner)] == ["HIGH"]
        assert [p.confidence for p in _find(root)] == ["REVIEW"]

    @pytest.mark.parametrize("name", ["Jesse", "Dr. Jesse"])
    def test_one_word_is_not_enough_of_a_name(self, root: Path, name: str) -> None:
        _page(root, ONE, "Jesse")
        _page(root, TWO, name)
        assert [p.confidence for p in _find(root)] == ["REVIEW"]


class TestOwnerBindings:
    OWNER = {"uid": ONE, "aliases": ["Ada Stone", "ada@example.com"]}

    def test_who_confirmed_a_page_is_not_whom_it_is_about(self, root: Path) -> None:
        _page(root, ONE, "Ada Stone")
        _page(root, TWO, "Carl Wirth", confirmed_by="Ada Stone", ruling_by="Ada Stone")
        assert _find(root, owner=self.OWNER) == []

    @pytest.mark.parametrize(
        ("name", "extra", "confidence"),
        [
            ("Ada Stone", {}, "HIGH"),
            ("user_ada", {}, "HIGH"),
            ("Carl Wirth", {"git_author": "ada@example.com"}, "REVIEW"),
            ("Carl Wirth", {"aliases": ["ada@example.com"]}, "REVIEW"),
        ],
    )
    def test_only_a_name_that_is_the_owners_is_certain(
        self, root: Path, name: str, extra: dict, confidence: str
    ) -> None:
        _page(root, ONE, "Ada Stone")
        _page(root, TWO, name, **extra)
        pairs = _find(root, owner=self.OWNER)
        assert [p.confidence for p in pairs] == [confidence]
        assert _apply(root, pairs, owner=self.OWNER).merged == (confidence == "HIGH")

    def test_a_page_renamed_since_the_report(self, root: Path) -> None:
        _page(root, ONE, "Ada Stone")
        path = _page(root, TWO, "Ada Stone")
        pairs = _find(root, owner=self.OWNER)
        path.write_text(path.read_text("utf-8").replace("Ada Stone", "Carl Wirth"), "utf-8")
        assert _apply(root, pairs, owner=self.OWNER).merged == 0
        assert path.exists()


class TestFootnotes:
    def _bodies(self, root: Path, a: str, b: str) -> str:
        first = _page(root, ONE, "Ada Stone", a, apollo_id="z")
        second = _page(root, TWO, "Ada B Stone", b, apollo_id="z")
        pair = DuplicatePair(ONE, TWO, "apollo_id", "HIGH", str(first), str(second))
        assert _apply(root, [pair]).merged == 1
        merged = first.read_text("utf-8")
        # Merging the same page again, as after a stopped run, adds nothing.
        _page(root, TWO, "Ada B Stone", b, apollo_id="z")
        assert _apply(root, [pair]).merged == 1
        assert first.read_text("utf-8") == merged
        return parse_frontmatter(merged)[1]

    def _source(self, body: str, claim: str) -> str:
        """The source the first marker after *claim* resolves to."""
        from athenaeum.footnote_markers import INLINE_MARKER_RE, parse_footnote_definitions

        marker = INLINE_MARKER_RE.search(body, body.index(claim))
        assert marker is not None
        return parse_footnote_definitions(body)[marker[1]]

    def test_each_claim_keeps_its_source(self, root: Path) -> None:
        body = self._bodies(
            root,
            "Lives in Oslo.[^1] Paints.[^src-1]\n\n[^1]: oslo\n[^src-1]: paint",
            "- Lives in Rome.[^1]\n  - Sings.[^src-1][^1]\n\n[^1]: rome\n[^src-1]: sing",
        )
        claims = {"Oslo": "oslo", "Paints": "paint", "Rome": "rome", "Sings": "sing"}
        assert {claim: self._source(body, claim) for claim in claims} == claims

    def test_a_label_defined_again_belongs_to_the_text_above_it(self, root: Path) -> None:
        body = self._bodies(
            root,
            "Oslo.[^1]\n\n[^1]: oslo",
            "Rome.[^1]\n\n[^1]: rome\n\n## Merged from x\n\nBonn.[^1]\n\n[^1]: bonn",
        )
        assert [self._source(body, c) for c in ("Oslo", "Rome", "Bonn")] == [
            "oslo", "rome", "bonn"
        ]  # fmt: skip

    def test_a_marker_without_a_source_does_not_find_a_wrong_one(self, root: Path) -> None:
        body = self._bodies(root, "Oslo.[^1]\n\n[^1]: oslo", "Rome.[^1] Bonn.[^9] Use `[^a-z]`.")
        with pytest.raises(KeyError):
            self._source(body, "Rome")
        assert "Use `[^a-z]`." in body  # code is no footnote

    @pytest.mark.parametrize(
        "text",
        [
            "The dev`s note.[^1] It`s here.",
            "Use ``a`b`` ok[^1] and ``c``.",
            "Use `a\nb` ok[^1] and `c`.",
            "Not closed.[^1]\n\n```\ncode",
            "```\n[^1]\n```\n\nAfter a block.[^1]",
        ],
    )
    @pytest.mark.parametrize("source", ["\n\n[^1]: rome", ""])
    def test_a_marker_beside_stray_backticks(self, root: Path, text: str, source: str) -> None:
        """With or without a source of its own, it never cites the other page's."""
        if source and "```\ncode" in text:
            text, source = f"{text.split('```')[0].rstrip()}{source}\n\n```\ncode", ""
        body = self._bodies(root, "Oslo.[^1]\n\n[^1]: oslo", text + source)
        merged = body.split(f"## Merged from {TWO}")[1]
        prose = merged.replace("```\n[^1]\n```", "")
        assert "[^1]" not in prose and f"[^{TWO}-1]" in prose


class TestInterruptedRun:
    def _pages(self, root: Path) -> tuple[Path, Path, DuplicatePair]:
        a = _page(root, ONE, "Ada Stone", "Canonical.", apollo_id="z", current_title="Engineer")
        b = _page(root, TWO, "Ada B Stone", "Absorbed.", apollo_id="z", current_title="Director")
        return a, b, DuplicatePair(ONE, TWO, "apollo_id", "HIGH", str(a), str(b))

    def _contacts(self, root: Path, *uids: str) -> Path:
        contacts = root.parent / "contacts"
        contacts.mkdir()
        for uid in uids:
            front = {"uid": uid, "pii": True, "emails": [f"{uid}@example.org"]}
            (contacts / f"{uid}-ada.md").write_text(render_frontmatter(front) + "\nR.\n", "utf-8")
        return contacts

    def _stop_before_the_fold(
        self, root: Path, pairs: list, contacts: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import contact_record_fold

        def stop(*args: Any, **kwargs: Any) -> None:
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(contact_record_fold, "fold_absorbed_contact_records", stop)
            with pytest.raises(KeyboardInterrupt):
                _apply(root, pairs, contacts_root=contacts)

    def test_stopped_before_the_absorbed_page_went(self, root: Path) -> None:
        a, b, pair = self._pages(root)
        absorbed = b.read_bytes()
        _apply(root, [pair])
        once = a.read_text("utf-8")
        b.write_bytes(absorbed)
        assert _apply(root, [pair]).merged == 1
        assert a.read_text("utf-8") == once
        assert once.count("another current job") == 1

    def test_stopped_before_the_links_and_the_contact_record(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _a, b, pair = self._pages(root)
        note = root / "wiki" / "note.md"
        note.write_text(f"[[{TWO}-ada]] and {TWO}\n", "utf-8")
        contacts = self._contacts(root, ONE, TWO)
        self._stop_before_the_fold(root, [pair], contacts, monkeypatch)
        assert not b.exists() and TWO in note.read_text("utf-8")

        report = _apply(root, [pair], contacts_root=contacts)
        assert (report.already_merged, report.contact_records_folded) == (1, 1)
        assert note.read_text("utf-8") == f"[[{ONE}-ada]] and {ONE}\n"
        again = _apply(root, [pair], contacts_root=contacts)
        assert (again.contact_records_folded, again.references_rewritten) == (0, 0)

    def test_three_pages_of_one_person_leave_nothing_unfinished(self, root: Path) -> None:
        for n, uid in enumerate((ONE, TWO, "cccc3333")):
            name = ("Ada Stone", "Ada B Stone", "Ada Stone PhD")[n]
            _page(root, uid, name, google_contact="people/c1", warm_score=n + 1)
        report = _apply(root, _find(root))
        assert (report.merged, report.already_merged) == (2, 1)
        assert (report.stale, report.errors) == ([], [])

    def test_a_survivor_merged_on_in_the_same_report(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B goes into A, the run stops, and the rerun merges A into C."""
        three = "cccc3333"
        a = _page(root, ONE, "Ada Stone", google_contact="c1", apollo_id="z")
        b = _page(root, TWO, "Ada B Stone", google_contact="c1")
        c = _page(root, three, "Ada Stone PhD", apollo_id="z")
        note = root / "wiki" / "note.md"
        note.write_text(f"[[{TWO}-ada]] [[{ONE}-ada]]\n", "utf-8")
        contacts = self._contacts(root, ONE, TWO, three)
        pairs = [
            DuplicatePair(ONE, TWO, "google_contact", "HIGH", str(a), str(b)),
            DuplicatePair(three, ONE, "apollo_id", "HIGH", str(c), str(a)),
        ]
        self._stop_before_the_fold(root, pairs, contacts, monkeypatch)
        report = _apply(root, pairs, contacts_root=contacts)
        assert (report.merged, report.already_merged, report.stale) == (1, 1, [])
        assert note.read_text("utf-8") == f"[[{three}-ada]] [[{three}-ada]]\n"
        assert [p.name for p in contacts.glob("*.md")] == [f"{three}-ada.md"]
        again = _apply(root, pairs, contacts_root=contacts)
        assert (again.already_merged, again.missing_canonical, again.stale) == (2, 0, [])

    def test_a_page_gone_without_a_merge_is_said(self, root: Path) -> None:
        _a, b, pair = self._pages(root)
        note = root / "wiki" / "note.md"
        note.write_text(f"[[{TWO}]]\n", "utf-8")
        b.unlink()
        report = _apply(root, [pair])
        assert len(report.stale) == 1
        assert note.read_text("utf-8") == f"[[{TWO}]]\n"

    @pytest.mark.parametrize(
        ("was", "now"),
        [
            ("name: Ada B Stone", "name: Dana Wirth"),
            ("name: Ada B Stone", "name: Ada Miller"),
            ("---\nuid", "---\naccess: board\nuid"),
        ],
    )
    def test_the_survivor_is_put_back_when_the_other_page_changes_midway(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, was: str, now: str
    ) -> None:
        """Written, then the absorbed page changed so that it may not be merged at all."""
        from athenaeum.storage import wiki_dir

        a, b, pair = self._pages(root)
        a.write_text(a.read_text("utf-8").replace("---\nuid", "---\naccess: internal\nuid", 1))
        before = a.read_bytes()
        real = wiki_dir._Pages.delete

        def delete(self: Any, name: str, *args: Any, **kwargs: Any) -> Any:
            if name == b.name and now not in b.read_text("utf-8"):
                assert a.read_bytes() != before
                b.write_text(b.read_text("utf-8").replace(was, now, 1), "utf-8")
            return real(self, name, *args, **kwargs)

        monkeypatch.setattr(wiki_dir._Pages, "delete", delete)
        report = _apply(root, [pair])
        assert report.merged == 0
        assert not any("kept changing" in e for e in report.errors)  # refused, not worn out
        assert a.read_bytes() == before
        assert b.exists()


class TestWayBack:
    """``--apply`` deletes pages, so it first checks that git can give them back."""

    def _ready(self, root: Path) -> tuple[Path, Path, Path]:
        a = _page(root, ONE, "Ada Stone", apollo_id="z")
        b = _page(root, TWO, "Ada Stone", apollo_id="z")
        report = root.parent / "pairs.yaml"
        report.write_text(pairs_to_yaml(_find(root)), "utf-8")
        return a, b, report

    def _refused(self, root: Path, report: Path, capsys: pytest.CaptureFixture[str]) -> str:
        before = {p: p.read_bytes() for p in (root / "wiki").iterdir()}
        assert _cli(root, "--apply", "--from", str(report)) == 1
        assert {p: p.read_bytes() for p in (root / "wiki").iterdir()} == before
        err = capsys.readouterr().err
        assert "Nothing was written" in err and "--without-history" in err
        return err

    def test_no_git(self, root: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _a, _b, report = self._ready(root)
        assert "no git history" in self._refused(root, report, capsys)
        assert _cli(root, "--apply", "--from", str(report), "--without-history") == 0
        assert len(list((root / "wiki").iterdir())) == 1

    @pytest.mark.parametrize("state", ["changed", "untracked", "ignored"])
    def test_a_page_git_does_not_have(
        self, root: Path, state: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        a, b, report = self._ready(root)
        if state != "changed":
            text = b.read_text("utf-8")
            b.unlink()
            if state == "ignored":
                (root / ".gitignore").write_text(f"wiki/{b.name}\n", "utf-8")
        _commit(root)
        if state == "changed":
            text = b.read_text("utf-8") + "A line more.\n"
        b.write_text(text, "utf-8")
        assert "1 page(s)" in self._refused(root, report, capsys)

    @pytest.mark.parametrize("committed", [True, False])
    def test_a_wiki_with_a_repository_of_its_own(self, root: Path, committed: bool) -> None:
        _a, _b, report = self._ready(root)
        _commit(root)
        _git(root / "wiki", "init", "-q")
        if committed:
            _commit(root / "wiki")
        assert _cli(root, "--apply", "--from", str(report)) == (0 if committed else 1)

    def test_committed_pages_are_merged_and_a_change_elsewhere_does_not_matter(
        self, root: Path
    ) -> None:
        _a, _b, report = self._ready(root)
        _commit(root)
        (root / "wiki" / "note.md").write_text("new\n", "utf-8")
        assert _cli(root, "--apply", "--from", str(report)) == 0
        assert len(list((root / "wiki").iterdir())) == 2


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
        a = _page(root, ONE, "Ada Stone", access="internal", apollo_id="z")
        b = _page(root, TWO, "Ada B Stone", access="board", apollo_id="z")
        c = _page(root, "cccc3333", "Carl Wirth", apollo_id="y")
        d = _page(root, "dddd4444", "Carl W", apollo_id="y")
        report = _apply(
            root,
            [
                DuplicatePair(ONE, TWO, "apollo_id", "HIGH", str(a), str(b)),
                DuplicatePair("cccc3333", "dddd4444", "apollo_id", "HIGH", str(c), str(d)),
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
        assert _differing(meta) == ["current_company", "current_title"]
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
        assert _differing(meta) == ["current_company"]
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
        assert "merged_from_differing" not in meta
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
        assert meta["merged_from_differing"] == {
            TWO: {"page": f"{TWO}-ada.md", "fields": ["birthplace", "valid_until"]}
        }

    def test_a_private_value_that_differs_is_named_and_never_copied(self, root: Path) -> None:
        """The read gate and ``storage.routes`` go by a field's name, which a copy under
        another key would escape."""
        meta, _ = _merged(
            root,
            {"email": "a@x.example", "phone": "1", "address": "Oslo", WORK: "people/c2"},
            {
                "email": "b@x.example",
                "phone": "+1 555 0100",
                "address": "9 Fjord Road",
                WORK: "people/c3",
                HOME: "people/c4",
            },
            google_contact_keys=[WORK],
        )
        assert _differing(meta) == ["address", "email", HOME, WORK, "phone"]
        text = (root / "wiki" / f"{ONE}-ada.md").read_text("utf-8")
        for private in ("b@x.example", "555 0100", "Fjord", "people/c3", "people/c4"):
            assert private not in text

    def test_a_chain_names_the_file_that_had_the_value(self, root: Path) -> None:
        a = _page(root, ONE, "Ada Stone", google_contact="c1", nick="A", city="Oslo")
        b = _page(root, TWO, "Ada B Stone", google_contact="c1", city="Rome")
        c = _page(root, "cccc3333", "Ada Stone PhD", google_contact="c1", nick="C", city="Bonn")
        pairs = [
            DuplicatePair(TWO, ONE, "google_contact", "HIGH", str(b), str(a)),
            DuplicatePair("cccc3333", TWO, "google_contact", "HIGH", str(c), str(b)),
        ]
        assert _apply(root, pairs).merged == 2
        meta, _ = parse_frontmatter(c.read_text("utf-8"))
        assert meta["merged_from_differing"] == {
            ONE: {"page": a.name, "fields": ["city", "nick"]},
            TWO: {"page": b.name, "fields": ["city"]},
        }

    def test_a_malformed_trail_does_not_stop_the_run(self, root: Path) -> None:
        meta, _ = _merged(
            root,
            {"city": "Oslo", "merged_from_differing": ["z"], "merged_from_sources": "import:a"},
            {"city": "Rome", "source": "import:b"},
        )
        assert meta["merged_from_differing"]["unreadable"] == ["z"]
        assert meta["merged_from_sources"] == {"unreadable": "import:a", TWO: "import:b"}

    def test_the_trail_of_an_earlier_merge(self, root: Path) -> None:
        meta, _ = _merged(
            root,
            {"merged_from": ["x1"]},
            {
                "merged_from": ["x2"],
                "merged_from_sources": {"x2": "import:old"},
                "merged_from_differing": {"x2": {"fields": ["birthplace"]}},
            },
        )
        assert meta["merged_from"] == ["x1", "x2", TWO]
        assert meta["merged_from_sources"] == {"x2": "import:old"}
        assert meta["merged_from_differing"] == {"x2": {"fields": ["birthplace"]}}

    @pytest.mark.parametrize("canonical", [{}, {"do_not_email": False}])
    def test_a_do_not_email_mark(self, root: Path, canonical: dict) -> None:
        meta, _ = _merged(root, canonical, {"do_not_email": True, "do_not_email_reason": "asked"})
        assert (meta["do_not_email"], meta["do_not_email_reason"]) == (True, "asked")

    def test_the_owners_address_stays_off_every_field(self, root: Path) -> None:
        owner = {"uid": "eeee5555", "emails": ["owner@example.com"], "aliases": []}
        mine = "Owner@Example.com"
        first = _page(root, ONE, "Ada Stone", apollo_id="z", email="ada@example.com")
        second = _page(
            root,
            TWO,
            "Ada B Stone",
            apollo_id="z",
            email=mine,
            primary_email=mine,
            alt_emails=[mine, "stone@example.com"],
            handles={"mail": mine, "chat": "ada"},
            contacts=[{"mail": mine}, {"mail": "stone@example.com"}],
            note=f"write to {mine}",
        )
        pair = DuplicatePair(ONE, TWO, "apollo_id", "HIGH", str(first), str(second))
        report = _apply(root, [pair], owner=owner)
        assert report.merged == 1
        meta, _ = parse_frontmatter(first.read_text("utf-8"))
        assert "owner@example.com" not in first.read_text("utf-8").lower()
        assert meta["email"] == "ada@example.com"
        assert meta["alt_emails"] == ["stone@example.com"]
        assert meta["handles"] == {"chat": "ada"}
        assert meta["contacts"] == [{"mail": "stone@example.com"}]
        assert set(report.owner_addresses_dropped) == {
            "email", "primary_email", "alt_emails", "handles", "contacts", "note"
        }  # fmt: skip
        assert meta["note"] == "write to [address removed]"
        assert _differing(meta) == ["contacts", "email", "handles", "note", "primary_email"]

    def test_an_address_that_only_ends_like_the_owners_stays(self) -> None:
        kept = {
            "assistant": "jan@example.com",
            "other": "x.an@example.com",
            "mirror": ["an@example.com.test"],
        }
        summary = "Runs Globex; met through <An@Example.com>."
        out = _merge_meta(
            {"uid": ONE, "name": "Ada Stone"},
            {"uid": TWO, "name": "Ada Stone", "summary": summary, **kept},
            TWO,
            owner={"uid": "eeee5555", "emails": ["an@example.com"], "aliases": []},
        )
        assert {k: out[k] for k in kept} == kept
        assert out["summary"] == "Runs Globex; met through <[address removed]>."
        assert _differing(out) == ["summary"]

    @pytest.mark.parametrize(
        "extra", [{"authored_by": "Ann Owner"}, {"aliases": ["owner@example.com"]}]
    )
    def test_a_page_the_owner_wrote_is_guarded_too(self, extra: dict) -> None:
        owner = {"uid": "eeee5555", "aliases": ["Ann Owner", "owner@example.com"]}
        out = _merge_meta(
            {"uid": ONE, "name": "Ada Stone", **extra},
            {"uid": TWO, "name": "Ada Stone", "emails": ["owner@example.com"]},
            TWO,
            owner=owner,
        )
        assert out["emails"] == []

    def test_links_to_the_absorbed_page_reach_the_merged_page(self, root: Path) -> None:
        for stem in (f"{TWO}-ada", "ada-b-stone"):  # with and without the uid in the name
            a = root / "wiki" / f"{ONE}-ada-stone.md"
            links = f"See [[{stem}]], [[{stem}|Ada]], [Ada]({stem}.md), [[{stem}-2]], [[{TWO}]]."
            _page(root, ONE, "Ada Stone", links, apollo_id="z").rename(a)
            b = root / "wiki" / f"{stem}.md"
            _page(root, TWO, "Ada B Stone", links, apollo_id="z").rename(b)
            other = root / "wiki" / "note.md"
            other.write_text(f"{links} The word {stem.split('-')[0]}.\n", "utf-8")
            pair = DuplicatePair(ONE, TWO, "apollo_id", "HIGH", str(a), str(b))
            assert _apply(root, [pair]).merged == 1
            want = f"See [[{ONE}-ada-stone]], [[{ONE}-ada-stone|Ada]], [Ada]({ONE}-ada-stone.md)"
            assert other.read_text("utf-8").startswith(want)
            # The survivor's own text too, also where both pages said the same.
            assert want in a.read_text("utf-8")
            assert f"[[{stem}]]" not in a.read_text("utf-8")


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
