# SPDX-License-Identifier: Apache-2.0
"""The merge into a one-word person page is told who else has that name (athenaeum#4511).

All names are invented.
"""

from __future__ import annotations

import json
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
from athenaeum.models import EntityAction, TokenUsage
from athenaeum.name_mentions import PersonNames
from athenaeum.person_registry import PersonRegistry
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
    "Other people in this note who are not the page's subject: Quillon Abernay. "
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
        "In this file, Quillon Abernay is not candidate aaaa0001. Leave what the file says "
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


def test_a_page_with_a_full_name_is_told_nothing(tmp_path: Path, content_reader) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaaa0001", "Quillon Marsh", aliases=("Quillon",))

    *_classify, merge = _calls(wiki, BOTH, content_reader, ["[]", MERGE])

    assert "not the page's subject" not in merge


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
