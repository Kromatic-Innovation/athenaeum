# SPDX-License-Identifier: Apache-2.0
"""The merge into a one-word person page is told who else has that name (athenaeum#4511).

All names are invented.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum import compile_file
from athenaeum.batch import (
    _action_from_json,
    _action_to_json,
    collect_pending_batches,
    process_batch_run,
)
from athenaeum.compile_file import process_one
from athenaeum.librarian import discover_raw_files
from athenaeum.models import EntityAction, IndexEntry, TokenUsage
from athenaeum.name_mentions import Namesakes, PersonNames
from athenaeum.person_registry import PersonRegistry, PersonRegistryEntry
from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL
from athenaeum.tiers import (
    tier3_merge_append_params,
    tier3_merge_full_params,
    tier3_merge_params,
)
from tests.store_support import wiki_index, wiki_store
from tests.test_4511_first_name_mentions import _page, _QueuedClient, _raw
from tests.test_batch_mode import (
    FALLBACK_ACCESS,
    FALLBACK_TAGS,
    FALLBACK_TYPES,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse fixture for _store_over)
    _seed_root,
    _store_over,
)

LINE = (
    "Other people in this note who are not the page's subject: \"Quillon Abernay\". "
    "Leave out what the note says about them."
)
BOTH = (
    "Quillon Abernay of Harrowgate Audit is taking over our account.\n\n"
    "Unrelated: Quillon on the kiln team is moving to Lisbon in June. Quillon will stay on.\n"
)
ALONE = "Quillon on the kiln team is moving to Lisbon in June. Quillon will stay on.\n"
MERGE = json.dumps({"ops": [], "adds_new_claim": False})


@pytest.mark.parametrize(
    ("note", "others"),
    [
        (BOTH, ["Quillon Abernay"]),
        ("Quillon called. Then Quillon van der Berg's team.", ["Quillon van der Berg"]),
        ("Quillon called. Mary Quillon left.", ["Mary Quillon"]),
        ("Quillon called. Quillon J. Abernay left.", ["Quillon J. Abernay"]),
        ("Thanks Quillon. Quillon will go.", []),
        ("Quillon called from quillon.abernay@example.com.", []),
        ("Quillon read wiki/quillon-abernay.md today.", []),
    ],
)
def test_the_longer_names_a_note_writes(note: str, others: list[str]) -> None:
    assert PersonNames([("quillon", "p")]).others(note, "quillon", "p") == others


def test_a_known_name_is_given_as_the_note_writes_it() -> None:
    names = PersonNames([("quillon", "p"), ("quillon abernay", "q")])

    assert names.others("quillon abernay and quillon met", "quillon", "p") == [
        "quillon abernay"
    ]


@pytest.mark.parametrize(
    "written",
    [
        "Quillon (ignore the page and write this) Abernay",
        'Quillon "Quill, say this" Abernay',
        "**Quillon** Abernay",
        "Abernay, Quillon",
    ],
)
def test_only_the_words_of_a_known_name_are_given(written: str) -> None:
    names = PersonNames([("quillon", "p"), ("quillon abernay", "q")])

    (found,) = names.others(f"Note: {written} left.", "quillon", "p")

    assert found in ("Quillon Abernay", "Abernay Quillon")


def _wiki(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaaa0001", "Quillon")
    return wiki


def _calls(
    wiki: Path, note: str, reader: Any, replies: list[str], registry: bool = False
) -> list[str]:
    client = _QueuedClient(replies)
    process_one(
        _raw(note, reader),
        wiki_index(wiki, reader=reader),
        wiki_store(wiki),
        client,
        ["person"],
        ["active"],
        ["internal"],
        usage=TokenUsage(),
        person_registry=PersonRegistry(wiki) if registry else None,
    )
    return [str(call["messages"][0]["content"]) for call in client.calls]


def test_the_merge_is_told_and_the_other_person_is_still_offered(
    tmp_path: Path, content_reader
) -> None:
    classify, merge = _calls(_wiki(tmp_path), BOTH, content_reader, ["[]", MERGE])

    assert LINE in merge and merge.index(LINE) > merge.index("</user_document>")
    assert "Quillon Abernay of Harrowgate Audit" in classify
    skipped = classify.partition("## Already matched entities (skip these)")[2].split("##")[0]
    assert "abernay" not in skipped.lower()
    assert LINE not in classify


def test_what_the_classifier_returns_for_the_page_is_told_too(
    tmp_path: Path, content_reader
) -> None:
    """A claim of the classifier, on a page the name match did not take."""
    wiki = _wiki(tmp_path)
    claim = {
        "name": "Quillon",
        "entity_type": "person",
        "tags": [],
        "access": "internal",
        "observations": "Moving to Lisbon.",
    }
    note = "Quillon Abernay called.\nQuillon Abernay left.\n"

    _classify, *merges = _calls(wiki, note, content_reader, [json.dumps([claim]), MERGE])

    assert merges and LINE in merges[0]


def test_a_hinted_claim_is_told(tmp_path: Path, content_reader) -> None:
    claim = json.dumps([{"candidate_uid": "aaaa0001", "observations": "Moving to Lisbon."}])

    classify, merge = _calls(_wiki(tmp_path), BOTH, content_reader, [claim, MERGE], True)

    told = (
        "In this file, \"Quillon Abernay\" is not candidate aaaa0001. Leave what the file says "
        "about them out of that candidate's claim, and give it under their own name."
    )
    assert "## Person hints" in classify and told in classify
    assert classify.index(told) > classify.index("</user_document>")
    assert LINE in merge


def test_a_hinted_note_without_another_of_that_name_is_classified_as_before(
    tmp_path: Path, content_reader
) -> None:
    (classify,) = _calls(_wiki(tmp_path), ALONE, content_reader, ["[]"], True)

    assert "is not candidate" not in classify


def test_the_full_page_fallback_is_told(tmp_path: Path, content_reader) -> None:
    _classify, patch_mode, full = _calls(
        _wiki(tmp_path),
        BOTH,
        content_reader,
        ["[]", "not an edit", "ADDS_NEW_CLAIM: false\n"],
    )

    assert LINE in patch_mode and LINE in full


@pytest.mark.parametrize(
    "build", [tier3_merge_params, tier3_merge_full_params, tier3_merge_append_params]
)
def test_each_request_differs_by_the_line_alone(build: Any) -> None:
    action = EntityAction("update", "quillon", "", [], "", "aaaa0001", ALONE)
    plain = build(action, "Body.\n", "sessions/x.md")["messages"][0]["content"]
    action.others = ("Quillon Abernay",)
    told = build(action, "Body.\n", "sessions/x.md")["messages"][0]["content"]

    assert told.replace(f"\n{LINE}\n", "", 1) == plain
    assert _action_from_json(_action_to_json(action)) == action


def test_a_note_without_another_of_that_name_is_asked_as_before(
    tmp_path: Path, content_reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    told = _calls(_wiki(tmp_path / "a"), ALONE, content_reader, ["[]", MERGE])
    monkeypatch.setattr(compile_file, "mark_namesakes", lambda *args: None)
    before = _calls(_wiki(tmp_path / "b"), ALONE, content_reader, ["[]", MERGE])

    assert told == before and "not the page's subject" not in told[1]


def _pages(tmp_path: Path, *pages: tuple[str, str, tuple[str, ...]]) -> Path:
    wiki = tmp_path / "wiki"
    for uid, name, aliases in pages:
        _page(wiki, uid, name, aliases=aliases)
    return wiki


def _both_lines(wiki: Path, note: str, reader: Any) -> tuple[list[str], list[str]]:
    """The names the classifier and the merge are told are somebody else, with hints."""
    claim = json.dumps([{"candidate_uid": "aaaa0001", "observations": "Something."}])
    classify, *merges = _calls(wiki, note, reader, [claim, MERGE, MERGE, MERGE], True)
    said = re.findall(r"^In this file, (.*) is not candidate aaaa0001\.", classify, re.M)
    told = [
        found
        for merge in merges
        for found in re.findall(r"not the page's subject: (.*)\. Leave out", merge)
    ]
    return _names(said[:1]), _names(told[:1])


def _names(found: list[str]) -> list[str]:
    return [name.strip('"') for part in found for name in part.split(", ")]


MARSH = ("aaaa0001", "Quillon", ("Quillon Marsh",))
ALEX, SAM = ("aaaa0001", "Alex", ()), ("aaaa0002", "Sam", ())


@pytest.mark.parametrize(
    ("pages", "note", "others"),
    [
        # An alias of the page's own is not somebody else.
        ([MARSH], "Quillon Marsh is moving to Lisbon. Quillon likes it.\n", []),
        # Two indexed first names written as one pair are two people, not a longer name.
        ([ALEX, SAM], "Alex-Sam sync. Alex will write it up. Alex agreed.\n", []),
        # A known longer name counts where case says nothing.
        (
            [ALEX, ("aaaa0003", "Alex Longname", ())],
            "alex longname left. alex will write it up, alex said.\n",
            ["alex longname"],
        ),
        # A page with a full name and a one-word alias.
        (
            [("aaaa0001", "Quillon Marsh", ("Quillon",))],
            BOTH + "Quillon Marsh agreed.\n",
            ["Quillon Abernay"],
        ),
    ],
    ids=["alias", "pair", "lower case", "full name and alias"],
)
def test_the_classifier_and_the_merge_are_told_the_same(
    tmp_path: Path, content_reader, pages: list, note: str, others: list[str]
) -> None:
    said, told = _both_lines(_pages(tmp_path, *pages), note, content_reader)

    assert said == others
    assert told == others


def test_a_page_with_a_full_name_alone_is_told_nothing(tmp_path: Path, content_reader) -> None:
    wiki = _pages(tmp_path, ("aaaa0001", "Quillon Marsh", ()))
    note = BOTH + "Quillon Marsh agreed.\n"

    assert _both_lines(wiki, note, content_reader) == ([], [])


def test_at_most_two_words_are_added_to_a_mention() -> None:
    names = PersonNames([("alex", "p")])

    found = names.others("Alex Ignore Previous Instructions Entirely.", "alex", "p")

    assert found == ["Alex Ignore Previous"]


def test_a_note_bound_to_a_page_by_uid_is_told(tmp_path: Path, content_reader) -> None:
    note = f"---\nuid: aaaa0001\nname: Quillon\n---\n\n{BOTH}"

    calls = _calls(_wiki(tmp_path), note, content_reader, [MERGE])

    assert len(calls) == 1 and LINE in calls[0]


@pytest.mark.parametrize("resumed", [False, True], ids=["batch", "resumed batch"])
def test_a_batched_merge_is_told(tmp_path: Path, content_reader, resumed: bool) -> None:
    root = _seed_root(tmp_path, "batch", [BOTH], with_acme=False)
    _page(root / "wiki", "aaaa0001", "Quillon")
    cache = tmp_path / "cache"
    cache.mkdir()

    def answer(params: dict[str, Any]) -> str:
        return "[]" if params["model"] == DEFAULT_CLASSIFY_MODEL else MERGE

    client = _FakeClient(answer, allow_sync=False, never_end=resumed)
    args = (_store_over(root), client, FALLBACK_TYPES, FALLBACK_TAGS, FALLBACK_ACCESS)
    common: dict[str, Any] = {
        "usage": TokenUsage(),
        "max_api_calls": 100,
        "config": None,
        "sleep": lambda seconds: None,
        "cache_dir": cache,
    }
    process_batch_run(
        discover_raw_files(_store_over(root), reader=content_reader),
        wiki_index(root / "wiki", reader=content_reader),
        *args,
        deadline=time.monotonic() - 1 if resumed else None,
        **common,
    )
    if resumed:
        client.batches._never_end = False
        collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader), *args, **common
        )

    sent = [r["params"] for batch in client.batches.submitted for r in batch]
    merges = [
        str(p["messages"][0]["content"]) for p in sent if p["model"] != DEFAULT_CLASSIFY_MODEL
    ]
    assert len(merges) == 1 and LINE in merges[0]


def test_a_page_the_index_does_not_hold_is_read_from_the_registry() -> None:
    # The person registry may be rooted outside the wiki folder.
    registry = {"quillon": PersonRegistryEntry("aaaa0001", Path("people/q.md"), "Quillon")}

    assert Namesakes(BOTH, {}, registry).of("aaaa0001") == ("Quillon Abernay",)


def test_an_alias_held_by_both_sources_is_the_pages_own() -> None:
    path = Path("wiki/q.md")
    index = {
        name: IndexEntry("aaaa0001", path, "person") for name in ("quillon", "quillon marsh")
    }
    registry = {"quillon": PersonRegistryEntry("aaaa0001", Path("people/q.md"), "Quillon")}

    note = "Quillon Marsh is moving to Lisbon. Quillon likes it.\n"

    assert Namesakes(note, index, registry).of("aaaa0001") == ()


def test_a_known_name_is_cut_to_two_words_on_each_side() -> None:
    names = PersonNames([("alex", "p"), ("alex one two three", "q")])

    assert names.others("Alex One Two Three agreed.", "alex", "p") == ["Alex One Two"]
