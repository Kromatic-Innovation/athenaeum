# SPDX-License-Identifier: Apache-2.0
"""A first name inside a longer personal name is not a mention (athenaeum#4511).

All names are invented.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum import name_mentions
from athenaeum.compile_file import process_one
from athenaeum.models import RawFile, TokenUsage
from athenaeum.name_mentions import PersonNames
from athenaeum.storage.routing import discard_counts, reset_discard_counts
from athenaeum.tiers import (
    _naming_pieces,
    _note_pieces,
    first_names,
    late_person_passages,
    note_excerpt,
    tier1_programmatic_match,
)
from tests.store_support import wiki_index, wiki_store


def _page(
    wiki: Path, uid: str, name: str, *, kind: str | None = "person", aliases: tuple[str, ...] = ()
) -> None:
    wiki.mkdir(parents=True, exist_ok=True)
    meta = [f"uid: {uid}", f"name: {name}"]
    if kind:
        meta.append(f"type: {kind}")
    if aliases:
        meta.append(f"aliases: [{', '.join(aliases)}]")
    front = "\n".join(meta)
    (wiki / f"{uid}.md").write_text(f"---\n{front}\n---\n\nBody.\n", encoding="utf-8")


def _raw(content: str, reader) -> RawFile:
    return RawFile(
        path=Path("/tmp/fake/sessions/20240407T120000Z-aabb0011.md"),
        source="sessions",
        timestamp="20240407T120000Z",
        uuid8="aabb0011",
        _content=content,
        reader=reader,
    )


@pytest.fixture
def both(tmp_path: Path, content_reader):
    """Pages "Alex" and "Alex Longname"."""
    wiki = tmp_path / "wiki"
    _page(wiki, "aaaa0001", "Alex")
    _page(wiki, "aaaa0002", "Alex Longname")
    return wiki


def _matched(wiki: Path, text: str, reader) -> list[str]:
    index = wiki_index(wiki, reader=reader)
    return sorted(m[0] for m in tier1_programmatic_match(_raw(text, reader), index))


class TestAcceptanceCriteria:
    match = staticmethod(_matched)

    @pytest.mark.parametrize(
        "text",
        [
            "Alex Longname called. Alex Longname left.",
            "alex longname called. alex longname left.",
            "ALEX LONGNAME CALLED. ALEX LONGNAME LEFT.",
        ],
    )
    def test_full_name_of_another_page_matches_only_that_page(
        self, both: Path, content_reader, text: str
    ) -> None:
        assert [n.lower() for n in self.match(both, text, content_reader)] == ["alex longname"]

    def test_hard_wrapped_full_name_of_another_page(
        self, both: Path, content_reader
    ) -> None:
        # The full-name key itself does not cross a line break (not changed here).
        text = "Sent to Alex\nLongname. Later Alex\nLongname replied."
        assert "alex" not in [n.lower() for n in self.match(both, text, content_reader)]

    def test_full_name_with_no_page_does_not_match_the_first_name_page(
        self, tmp_path: Path, content_reader
    ) -> None:
        _page(tmp_path / "wiki", "aaaa0001", "Alex")
        text = "Alex Other called. Alex Other left."
        assert self.match(tmp_path / "wiki", text, content_reader) == []

    def test_first_name_on_its_own_still_matches_beside_a_full_name(
        self, both: Path, content_reader
    ) -> None:
        text = "Alex Longname was there. Alex spoke first. Later alex left."
        assert len(self.match(both, text, content_reader)) == 2


def _counted(text: str, *, own: tuple[str, ...] = ("Alex",), others: tuple[str, ...] = ()) -> int:
    names = PersonNames(
        [(n, "page") for n in own] + [(n, f"other{i}") for i, n in enumerate(others)]
    )
    return names.standalone(text, "alex", "page")[1]


@pytest.mark.parametrize(
    "text",
    [
        "Sam Alex Other",
        "Sam-Alex Other",
        "Robin Alex",
        "I met Robin Alex.",
        "Alex Other",
        "Alex-Marie",
        "Alex J. Other",
        "Alex J.",
        "J. Alex",
        "Alex van der Berg",
        "Alex de la Cruz",
        "Alex al-Rashid",
        "Alex d'Angelo",
        "Alex O'Brien",
        "Alex \u00c9toile",
        "Alex \u041f\u0435\u0442\u0440\u043e\u0432",
        "Alex OTHER",
        "Alex Dean",
        "Alex March",
        "alex.other@example.com",
        "example.com/in/alex-other",
        "x@alex.example",
        "O'Alex",
        "Alex Other's",
    ],
)
def test_part_of_a_longer_name(text: str) -> None:
    assert _counted(text) == 0


@pytest.mark.parametrize(
    "text",
    [
        "Alex",
        "Alex.",
        "Alex, Sam and Robin",
        "Alex (Other)",
        "Alex said hello",
        "Alex\nThe team met.",
        "Alex\nShipping starts Monday.",
        "Alex\n\nOther business",
        "Robin\nAlex",
        "Alex Monday at ten",
        "Dean Alex",
        "March Alex",
        "alex@example.com",
        "@alex",
        "github.com/alex.",
        "Alex/Sam paired",
        "Alex Will call",
        "Alex I think so",
        "## Alex Action Items",
        "## Meeting Alex",
        "- Alex\n- Sam",
        "| Alex | Owner |",
        "Alex's Monday",
        "Alex\u2019s plan",
        "Acme's Alex",
        "Dr. Alex",
        "Dr Alex",
        "Hi Alex",
        "Met Alex",
        "Ask Alex",
        "Yesterday Alex",
        "QA Alex",
        "pre-Alex",
        "Alex-led work",
        "l'Alex",
        "@Alex",
        "**Alex** Other",
        "Alex y Sam",
        "alex other",
        "ALEX CALLED",
        "Alex \u8bf4",
        "\u8bf4 Alex",
    ],
)
def test_still_a_mention(text: str) -> None:
    assert _counted(text) == 1


class TestOwnNames:
    def test_the_pages_surname_beside_the_first_name_counts(self) -> None:
        own = ("Alex", "Alex Longname")
        assert _counted("Alex J. Longname", own=own) == 1
        assert _counted("Alex L.", own=own) == 1
        assert _counted("Alex J.R. Longname", own=own) == 1
        assert _counted("Alex J. Other", own=own) == 0
        assert _counted("Longname Alex", own=own) == 1
        assert _counted("Alex Other", own=own) == 0

    def test_a_known_name_counts_whatever_the_case(self) -> None:
        assert _counted("alex other", others=("Alex Other",)) == 0


def test_a_hyphenated_first_name_finds_its_longer_names() -> None:
    names = PersonNames([("Jean-Paul", "page"), ("Jean-Paul Longname", "other")])
    assert names.standalone("jean-paul longname", "jean-paul", "page")[1] == 0


class TestOtherPagesAreUnchanged:
    @pytest.mark.parametrize("kind", ["company", None])
    def test_not_a_person(self, tmp_path: Path, content_reader, kind: str | None) -> None:
        _page(tmp_path / "wiki", "aaaa0001", "Alex", kind=kind)
        text = "Alex Other called. Alex Other left."
        assert _matched(tmp_path / "wiki", text, content_reader) == ["alex"]

    def test_one_word_alias_counts_like_a_title(self, tmp_path: Path, content_reader) -> None:
        _page(tmp_path / "wiki", "aaaa0002", "Alexandra Longname", aliases=("Alex",))
        wiki = tmp_path / "wiki"
        assert _matched(wiki, "Alex Other. Alex Other.", content_reader) == []
        assert _matched(wiki, "Alex Longname. Alex Longname.", content_reader) == ["alex"]

    def test_a_long_first_name_needs_one_mention_on_its_own(
        self, tmp_path: Path, content_reader
    ) -> None:
        # Eight characters pass the density gate with any count, none included.
        _page(tmp_path / "wiki", "aaaa0001", "Alexandra")
        assert _matched(tmp_path / "wiki", "Alexandra Other called.", content_reader) == []
        assert _matched(tmp_path / "wiki", "Alexandra called.", content_reader) == ["alexandra"]


def test_each_skip_is_logged_without_note_text(
    tmp_path: Path, content_reader, caplog: pytest.LogCaptureFixture
) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaaa0001", "Alex")
    caplog.set_level(logging.INFO)
    text = "Alex Zyxwv called. Alex Zyxwv left."
    _matched(wiki, text, content_reader)
    said = [r.getMessage() for r in caplog.records if "athenaeum#4511" in r.getMessage()]
    assert len(said) == 1
    for line in said:
        assert "beside another name word" in line
        assert "aabb0011" in line
        assert "Zyxwv" not in line


class TestLongNoteExcerpt:
    def test_a_full_name_page_drops_only_another_surname(self) -> None:
        filler = ("Nothing to report here. " * 40 + "\n\n") * 12
        note = (
            f"Alex Longname opened.\n\n{filler}"
            f"Alex Other raised OTHERFACT. {'It went on. ' * 70}\n\n{filler}"
            f"Alex Monday said MONDAYFACT.\n\n{filler}"
        )
        excerpt, _left = note_excerpt(note, "Alex Longname", first_name="Alex")
        assert "MONDAYFACT" in excerpt
        assert "OTHERFACT" not in excerpt

    def test_a_one_word_person_name_skips_longer_names(
        self, both: Path, content_reader
    ) -> None:
        note = (
            "Alex opened.\n\n## Alex Longname\n\nFact one.\n\n"
            "Alex Longname said two.\n\nAlex said three."
        )
        pieces = _note_pieces(note)
        index = wiki_index(both, reader=content_reader)
        matched = tier1_programmatic_match(_raw(note, content_reader), index)
        given = first_names(matched, index)["alex"]
        mentions, sections = _naming_pieces(note, pieces, "alex", given)
        said = [note[slice(*pieces[i])].strip() for i in sorted(mentions)]
        assert said == ["Alex opened.", "Alex said three."]
        assert not sections
        # A page of another type gives no names of its own, and takes every passage.
        assert len(_naming_pieces(note, pieces, "Alex", "")[0]) == 4

    def test_a_hinted_one_word_person_skips_longer_names(self) -> None:
        note = "x " * 3000 + "\n\nAlex Other said OTHERFACT.\n\n" + "y " * 500
        assert late_person_passages(note, [("u", "Alex", ())], read_end=100)[1] == []

    def test_first_name_returns_when_the_one_word_page_is_not_matched(
        self, both: Path, content_reader
    ) -> None:
        index = wiki_index(both, reader=content_reader)
        matched = tier1_programmatic_match(
            _raw("Alex Longname and Alex Longname.", content_reader), index
        )
        assert first_names(matched, index) == {"alex longname": "alex"}


@pytest.mark.parametrize("named", ["Alex", "Alex Other"])
def test_what_the_classifier_names_after_a_skip(
    tmp_path: Path, content_reader, monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    # A wrong skip is recoverable: the classifier's "Alex" joins the existing page,
    # and another person's full name makes a page of its own.
    vectors: dict[str, int] = {}

    def apart(texts: list[str]) -> list[list[float]]:
        at = [vectors.setdefault(t, len(vectors)) for t in texts]
        return [[float(i == n) for i in range(64)] for n in at]

    monkeypatch.setattr("athenaeum.embedding._get_ef", lambda: apart)
    wiki = tmp_path / "wiki"
    _page(wiki, "aaaa0001", "Alex")
    before = (wiki / "aaaa0001.md").read_bytes()
    found = json.dumps(
        [
            {
                "name": named,
                "entity_type": "person",
                "tags": [],
                "access": "internal",
                "observations": "Leads support.",
            }
        ]
    )
    merge = json.dumps(
        {"ops": [{"op": "append_section", "text": "- Leads support."}], "adds_new_claim": True}
    )
    client = _QueuedClient([found, merge if named == "Alex" else f"# {named}\n\nLeads support."])

    result = process_one(
        _raw("Pairing Alex with support. Pairing Alex again.", content_reader),
        wiki_index(wiki, reader=content_reader),
        wiki_store(wiki),
        client,
        ["person"],
        ["active"],
        ["internal"],
        usage=TokenUsage(),
    )

    changed = (wiki / "aaaa0001.md").read_bytes() != before
    assert changed == (named == "Alex")
    assert len(result.created) == (named != "Alex")


class _QueuedClient:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []
        self.messages = self

    def create(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        response = MagicMock()
        response.content = [MagicMock(text=self._responses.pop(0))]
        response.stop_reason = "end_turn"
        return response


def test_single_note_path_offers_the_other_person_as_new(
    tmp_path: Path, content_reader
) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaaa0001", "Alex")
    before = (wiki / "aaaa0001.md").read_bytes()
    client = _QueuedClient([json.dumps([])])

    process_one(
        _raw("Alex Other joined. Alex Other leads support.", content_reader),
        wiki_index(wiki, reader=content_reader),
        wiki_store(wiki),
        client,
        ["person"],
        ["active"],
        ["internal"],
        usage=TokenUsage(),
    )

    assert len(client.calls) == 1, "one classify call, no write to the Alex page"
    prompt = client.calls[0]["messages"][0]["content"]
    assert "Alex Other" in prompt
    assert "aaaa0001" not in prompt
    skip_list = prompt.partition("## Already matched entities (skip these)")[2].split("##")[0]
    assert "alex" not in skip_list.lower()
    assert (wiki / "aaaa0001.md").read_bytes() == before


def test_a_plain_address_is_not_counted_beside_a_longer_name() -> None:
    assert _counted("From: Alex Other <alex@example.com>") == 0
    assert _counted("alex@example.com") == 1
    assert _counted("Alex Other. Alex said so. @alex") == 1


@pytest.mark.parametrize("text", ["Alex Longname's plan", "Alex J. Longname's plan"])
def test_the_pages_surname_in_the_possessive_counts(text: str) -> None:
    assert _counted(text, own=("Alex", "Alexandra Longname")) == 1


@pytest.mark.parametrize("text", ["## Alex Decisions", "Alex Review PR", "Alex Follow-up"])
def test_a_section_noun_after_the_name_is_no_surname(text: str) -> None:
    assert _counted(text) == 1


def test_an_address_header_does_not_match_the_first_name_page(
    tmp_path: Path, content_reader
) -> None:
    _page(tmp_path / "wiki", "aaaa0001", "Alex")
    text = "From: Alex Other <alex@example.com>\nCc: Alex Other <alex@example.com>"
    assert _matched(tmp_path / "wiki", text, content_reader) == []


def _beside(text: str) -> int:
    """Mentions of "alex" counted, with pages "Alex" and "Alex Longname"."""
    return _counted(text, others=("Alex Longname",))


@pytest.mark.parametrize(
    "text",
    [
        "Alex Longname came. [Alex](https://example.com/t) spoke. "
        "[Alex](https://example.com/t) left.",
        "Alex Longname came. Paired with Sam/Alex. Then Sam/Alex.",
    ],
)
def test_link_text_and_a_slash_are_no_address(
    tmp_path: Path, content_reader, both: Path, text: str
) -> None:
    assert _beside(text) == 2
    assert _matched(both, text, content_reader) == ["alex", "alex longname"]


@pytest.mark.parametrize(
    "text",
    [
        "Interviewed Alex",
        "Tagged Alex",
        "Both Alex and Sam",
        "Someone Alex knows",
        "Remember Alex",
        "Like Alex",
        "Alex Thanks Sam",
        "Alex Hey",
        "Alex Great work",
    ],
)
def test_common_words_beside_the_name(text: str) -> None:
    assert _counted(text) == 1


@pytest.mark.parametrize("text", ["Alex-Sam sync", "Sam-Alex sync", "Alex X Sam", "Sam X Alex"])
def test_two_first_names_as_a_pair(text: str) -> None:
    assert _counted(text, others=("Sam Other",)) == 1
    # The other part has to be a known first name.
    assert _counted(text) == 0


@pytest.mark.parametrize(
    "text",
    [
        "Longname, Alex",
        "**Alex** Longname",
        'Alex "Ace" Longname',
        "Alex (Ace) Longname",
        "Alex \u2013 Longname",
    ],
)
def test_a_known_longer_name_written_another_way(text: str) -> None:
    assert _beside(text) == 0


class TestFullNamePagesKeepTheirPassages:
    filler = "".join(f"Para {i}. " + "Nothing to report here. " * 40 + "\n\n" for i in range(12))

    def _note(self, said: str) -> str:
        return (
            f"Alex Longname opened. Alex Other came.\n\n{self.filler}{said} "
            f"{'It went on. ' * 70}\n\n{self.filler}End."
        )

    @pytest.mark.parametrize(
        "said",
        [
            "Interviewed Alex about FACTX.",
            "[Alex](https://example.com/t) said FACTX.",
            "Robin Alex said FACTX.",
        ],
    )
    def test_excerpt_and_late_passages(self, said: str) -> None:
        note = self._note(said)
        excerpt, _left = note_excerpt(note, "alex longname", first_name="alex")
        assert "FACTX" in excerpt
        passages, _uids, _late_left = late_person_passages(
            note, [("u", "Alex Longname", ())], read_end=2000
        )
        assert "FACTX" in passages

    def test_a_one_word_alias_of_a_full_name_page_keeps_them_too(
        self, tmp_path: Path, content_reader
    ) -> None:
        _page(tmp_path / "wiki", "aaaa0002", "Alex Longname", aliases=("Alex",))
        index = wiki_index(tmp_path / "wiki", reader=content_reader)
        note = self._note("Robin Alex said FACTX.")
        path = index.lookup("alex").path
        assert "alex" not in first_names([("alex", "aaaa0002", path)], index)
        passages, _uids, _late_left = late_person_passages(
            note, [("u", "Alex Longname", ("Alex",))], read_end=2000
        )
        assert "FACTX" in passages


class TestSkippedOnlyPastTheReadLimit:
    """The classifier cannot name what it does not read, so the skip is counted."""

    rule = "longer_name_past_read_limit"

    @pytest.mark.parametrize("before", [0, 5000])
    def test_counted(self, tmp_path: Path, content_reader, before: int) -> None:
        _page(tmp_path / "wiki", "aaaa0001", "Alex")
        reset_discard_counts()
        text = "x " * (before // 2) + "Alex Other called. Alex Other left."
        assert _matched(tmp_path / "wiki", text, content_reader) == []
        assert discard_counts().get(self.rule, 0) == (1 if before else 0)


def test_the_eval_cases_show_the_model_what_the_rule_decides(
    tmp_path: Path, content_reader
) -> None:
    from tests.evals.test_first_name_eval import load_cases, run_case, score

    asked = {}
    for case in load_cases():
        client = _QueuedClient(["[]"] * 3)
        gained = run_case(case, client, tmp_path / case["id"], content_reader)
        asked[case["id"]] = str(client.calls[0])
        assert gained == ""
        assert score(case, gained)[0] == bool(case.get("unchanged"))

    # The page is put to the classifier only when the note is about that Quillon.
    assert "fn-person-quillon" not in asked["first_name_other_person"]
    assert "fn-person-quillon" in asked["first_name_right_person"]
    assert "fn-person-quillon" in asked["first_name_both"]


@pytest.mark.parametrize("pair", ["Alex-Sam", "Alex X Sam"])
def test_a_pair_keeps_its_passage_in_a_long_note(pair: str) -> None:
    filler = "".join(f"Para {i}. " + "Nothing to report here. " * 40 + "\n\n" for i in range(12))
    note = f"Alex opened.\n\n{filler}{pair}: FACTX. {'It went on. ' * 70}\n\n{filler}End."

    excerpt, _left = note_excerpt(note, "alex", first_name="alex")
    passages, _uids, _late_left = late_person_passages(note, [("u", "Alex", ())], read_end=2000)

    assert "FACTX" in excerpt
    assert "FACTX" in passages


class _RightAnswers(_QueuedClient):
    """Answers by the kind of request, as a model that keeps the two people apart."""

    def __init__(self) -> None:
        super().__init__([])

    def create(self, **kwargs: object) -> object:
        asked = str(kwargs["messages"][0]["content"])
        if "## Existing page content" in asked:
            text = "Quillon is moving to Lisbon in June."
            reply = json.dumps(
                {"ops": [{"op": "append_section", "text": text}], "adds_new_claim": True}
            )
        elif "## Raw observation" in asked:
            other = {
                "name": "Quillon Abernay",
                "entity_type": "person",
                "tags": [],
                "access": "internal",
                "observations": "Is taking over the account.",
            }
            kiln = {"candidate_uid": "fn-person-quillon", "observations": "Moving to Lisbon."}
            reply = json.dumps([kiln, other])
        else:
            reply = "# Quillon Abernay\n\nQuillon Abernay is taking over the account."
        self._responses = [reply]
        return super().create(**kwargs)


def test_the_live_eval_body_runs_offline(
    tmp_path: Path, content_reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The paid case's own body, against a fake client."""
    from tests.evals import test_first_name_eval as module

    monkeypatch.setattr(module, "build_live_client", lambda: _QueuedClient(["[]"] * 3))
    session = MagicMock()
    first, _right, both = module.load_cases()

    module.test_first_name_case(first, False, session, None, MagicMock(), tmp_path, content_reader)

    assert session.record_case.call_args.kwargs["passed"] is True

    # A model that does it right passes every trial: the other person's page is
    # written where the check looks for it.
    monkeypatch.setattr(module, "build_live_client", _RightAnswers)
    module.test_first_name_case(
        both, False, session, None, MagicMock(), tmp_path / "right", content_reader
    )
    assert session.record_case.call_args.kwargs["detail"].startswith("5 of 5 passed")

    # A model that writes nothing passes no trial of the note naming both.
    monkeypatch.setattr(module, "build_live_client", lambda: _QueuedClient(["[]"] * 3))
    with pytest.raises(AssertionError, match="0 of 5 passed.*no other page says 'abernay'"):
        module.test_first_name_case(
            both, False, session, None, MagicMock(), tmp_path / "both", content_reader
        )


@pytest.mark.parametrize(
    "text",
    [
        "See wiki/alex-other.md and wiki/alex-other.md",
        "See wiki/alex-longname.md and wiki/alex-longname.md",
        "In ~/people/alex-longname/notes and ~/people/alex-longname/notes",
        "See alex-longname.md and alex_longname.pdf",
    ],
)
def test_a_file_path_naming_someone_else_does_not_count(text: str) -> None:
    assert _beside(text) == 0


def test_a_path_with_only_the_page_name_counts() -> None:
    assert _beside("See wiki/alex.md and wiki/alex.md") == 2


def test_a_hyphenated_indexed_first_name_is_no_pair() -> None:
    others = ("Alex-Marie Other", "Marie Else")
    assert _counted("Alex-Marie spoke.", others=others) == 0
    assert _counted("Then Alex-Marie spoke.", others=others) == 0
    assert _counted("Alex-Marie spoke.", others=("Marie Else",)) == 1


@pytest.mark.parametrize(
    "text, others",
    [
        ("Robin, Alex, Sam", ("Alex Robin",)),
        ("Sam, Robin, Alex, Kit", ("Alex Robin",)),
        ("* Alex\n* Grant\n", ("Alex Grant",)),
    ],
)
def test_a_list_of_first_names_is_not_a_known_name(text: str, others: tuple) -> None:
    assert _counted(text, others=others) == 1


@pytest.mark.parametrize("late, counted", [("Alex Other left.", 1), ("Nobody left.", 0)])
def test_a_skip_past_the_read_limit_after_an_early_one(
    tmp_path: Path, content_reader, late: str, counted: int
) -> None:
    _page(tmp_path / "wiki", "aaaa0001", "Alex")
    reset_discard_counts()
    text = "Alex Other called. " + "x " * 2500 + late
    assert _matched(tmp_path / "wiki", text, content_reader) == []
    assert discard_counts().get("longer_name_past_read_limit", 0) == counted


@pytest.mark.parametrize("unit", ["alex/", "alex."])
def test_one_token_is_worked_out_once(monkeypatch: pytest.MonkeyPatch, unit: str) -> None:
    """Characters examined grow with the note, not with its square."""
    seen: list[int] = []
    for name in ("_ADDRESS_CHAR", "_SEGMENT"):
        real = getattr(name_mentions, name)

        class Counting:
            def match(self, *args: object, real=real) -> object:
                seen.append(1)
                return real.match(*args)

            def __getattr__(self, attr: str, real=real) -> object:
                return getattr(real, attr)

        monkeypatch.setattr(name_mentions, name, Counting())
    costs = []
    for repeats in (100, 400):
        seen.clear()
        _counted(unit * repeats)
        costs.append(len(seen))
    assert costs[1] < 8 * max(costs[0], 1)


@pytest.mark.parametrize(
    "text",
    [
        "Write to jean-paul@example.com today",
        "Ask @jean-paul today",
        "See wiki/jean-paul.md today",
        "See example.com/in/jean-paul today",
    ],
)
def test_a_hyphenated_name_in_its_own_address_counts(text: str) -> None:
    assert _jean_paul(text) == 1


@pytest.mark.parametrize(
    "own, text",
    [
        (("Alex",), "Write to alex-other@example.com today"),
        (("Alex Smith-Jones", "Alex"), "Write to alex.other@example.com today"),
    ],
)
def test_another_name_in_an_address_still_does_not_count(own: tuple, text: str) -> None:
    assert _counted(text, own=own, others=("Jean Other",)) == 0


def test_a_hyphenated_surname_in_an_address_is_the_page() -> None:
    own = ("Alex Smith-Jones", "Alex")
    assert _counted("Write to alex.smith-jones@example.com today", own=own) == 1


@pytest.mark.parametrize(
    "text",
    ["Write to jean-paul-other@example.com today", "See wiki/jean-paul-other.md today"],
)
def test_another_name_beside_a_hyphenated_one_does_not_count(text: str) -> None:
    assert _jean_paul(text) == 0


def test_another_person_with_a_shared_part_does_not_count_for_the_page() -> None:
    names = PersonNames([("Jean-Paul", "page"), ("Jean Other", "other")])
    assert names.standalone("Write to jean-other@example.com", "jean-paul", "page")[:2] == (0, 0)


def _jean_paul(text: str) -> int:
    names = PersonNames([("Jean-Paul", "page"), ("Jean Other", "other")])
    return names.standalone(text, "jean-paul", "page")[1]
