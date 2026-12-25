# SPDX-License-Identifier: Apache-2.0
"""An engine-made ``distinct`` verdict is compared again after a rewrite (athenaeum#4226).

Synthetic pages and a fake backend only.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum.comparator import ComparatorPage, page_from_text, record_comparison
from athenaeum.content_hashing import content_hash
from athenaeum.storage import facade_for
from athenaeum.storage.runlock import RunLock
from athenaeum.verdicts import (
    Basis,
    build_verdict_entry,
    lookup_pair,
    read_failed_attempts,
    select_stale_for_changed_page,
)
from tests.conflict_fakes import conflict_client

_COORDS = "subject: backups\nclaimed_scope: engineering\nvalid_from: '2026-01-01'\n"
_A = "Backups run nightly."
_B = "Backups need a token."
_B_REWRITTEN = "Backups never run."

_COMPATIBLE = {"content_relation": "compatible"}
_BOTH_TRUE = {"content_relation": "conflicting", "both_can_be_true": True}
_CONFLICTING = {"content_relation": "conflicting"}
#: The claims were asked for and not all given.
_UNSTATED = _CONFLICTING | {
    "claim_a": "claim of A",
    "claim_b": "claim of B",
    "why_incompatible": "",
}


def _page(name: str, body: str, extra: str = "", coords: str | None = None) -> ComparatorPage:
    coords = _COORDS if coords is None else coords
    return page_from_text(name, f"---\nname: {name}\ntype: concept\n{coords}{extra}---\n\n{body}\n")


def _client(payload: dict[str, Any]) -> Any:
    return conflict_client(json.dumps(payload))


def _record(root: Path, a: ComparatorPage, b: ComparatorPage, client: Any, **kw: Any) -> dict:
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    with RunLock(root) as lock:
        return record_comparison(facade_for(root), a, b, client=client, lock=lock, **kw)


def _entry(root: Path) -> Any:
    return lookup_pair(facade_for(root), "page-a+page-b")


@pytest.mark.parametrize("first", [_COMPATIBLE, _BOTH_TRUE], ids=["compatible", "both-true"])
def test_a_rewritten_page_is_compared_again(tmp_path: Path, first: dict) -> None:
    a = _page("page-a", _A)
    _record(tmp_path, a, _page("page-b", _B), _client(first))
    assert _entry(tmp_path).verdict == "distinct"

    client = _client(_CONFLICTING)
    again = _record(tmp_path, a, _page("page-b", _B_REWRITTEN), client)

    assert client.messages.create.call_count == 1
    assert again["reopened"] == "page-changed-since-distinct"
    assert _entry(tmp_path).verdict == "contradiction"


@pytest.mark.parametrize(
    "extra",
    ["", "contradictions_detected: true\n", "memory_class: fact\nlast_audited: '2026-02-02'\n"],
    ids=["unchanged", "contested-flag", "backfill-and-audit-stamps"],
)
def test_an_unchanged_body_is_not_compared_again(tmp_path: Path, extra: str) -> None:
    a = _page("page-a", _A)
    _record(tmp_path, a, _page("page-b", _B), _client(_COMPATIBLE))

    client = _client(_CONFLICTING)
    again = _record(tmp_path, a, _page("page-b", _B, extra), client)

    assert again["skipped"] == "fresh"
    assert client.messages.create.call_count == 0


def _store_full_text_hashes(root: Path, a: ComparatorPage, b: ComparatorPage) -> None:
    """Rewrite the pair's row as one written before athenaeum#4226."""
    (month,) = (root / "wiki" / "_verdicts").glob("*.jsonl")
    row = json.loads(month.read_text(encoding="utf-8"))
    row["basis"]["content_hashes"] = [content_hash(a.text), content_hash(b.text)]
    month.write_text(json.dumps(row) + "\n", encoding="utf-8")


def test_an_older_row_for_unchanged_pages_stays_fresh(tmp_path: Path) -> None:
    a, b = _page("page-a", _A), _page("page-b", _B)
    _record(tmp_path, a, b, _client(_COMPATIBLE))
    _store_full_text_hashes(tmp_path, a, b)

    client = _client(_CONFLICTING)
    assert _record(tmp_path, a, b, client)["skipped"] == "fresh"
    assert client.messages.create.call_count == 0


def test_an_older_row_for_a_rewritten_page_is_compared_again(tmp_path: Path) -> None:
    a, b = _page("page-a", _A), _page("page-b", _B)
    _record(tmp_path, a, b, _client(_COMPATIBLE))
    _store_full_text_hashes(tmp_path, a, b)

    client = _client(_CONFLICTING)
    _record(tmp_path, a, _page("page-b", _B_REWRITTEN), client)

    assert client.messages.create.call_count == 1


def test_a_caller_that_may_not_reopen_is_told_the_pair_waits(tmp_path: Path) -> None:
    a = _page("page-a", _A)
    _record(tmp_path, a, _page("page-b", _B), _client(_COMPATIBLE))

    client = _client(_CONFLICTING)
    again = _record(tmp_path, a, _page("page-b", _B_REWRITTEN), client, may_reopen_changed=False)

    assert again["skipped"] == "waiting"
    assert client.messages.create.call_count == 0
    assert _entry(tmp_path).verdict == "distinct"


def test_a_failed_reopening_leaves_the_pair_for_the_next_run(tmp_path: Path) -> None:
    a, b = _page("page-a", _A), _page("page-b", _B_REWRITTEN)
    _record(tmp_path, a, _page("page-b", _B), _client(_COMPATIBLE))
    failed = _record(tmp_path, a, b, None)
    assert failed["ok"] is False

    client = _client(_CONFLICTING)
    _record(tmp_path, a, b, client)

    assert client.messages.create.call_count == 1


_OTHER_SUBJECT = "subject: restores\nclaimed_scope: engineering\nvalid_from: '2026-01-01'\n"
_REFINES = "refines:\n  - page-b\n"


def test_a_gate_1_row_is_kept_while_gate_1_still_separates(tmp_path: Path) -> None:
    a = _page("page-a", _A, _REFINES)
    first = _record(tmp_path, a, _page("page-b", _B), None)
    assert first["outcome"].comparator_version.startswith("v1.gate1")

    client = _client(_CONFLICTING)
    again = _record(tmp_path, a, _page("page-b", _B_REWRITTEN), client)

    assert again["skipped"] == "fresh"
    assert client.messages.create.call_count == 0


def test_a_gate_1_row_is_compared_once_gate_1_no_longer_separates(tmp_path: Path) -> None:
    b = _page("page-b", _B)
    _record(tmp_path, _page("page-a", _A, _REFINES), b, None)

    client = _client(_CONFLICTING)
    _record(tmp_path, _page("page-a", _A), b, client)

    assert client.messages.create.call_count == 1


def test_a_row_backed_by_an_answered_coordinate_is_not_reopened(tmp_path: Path) -> None:
    a = _page("page-a", _A)
    _record(
        tmp_path,
        a,
        _page("page-b", _B),
        _client(_COMPATIBLE),
        coord_origins={"subject": "dec-1"},
    )

    client = _client(_CONFLICTING)
    again = _record(tmp_path, a, _page("page-b", _B_REWRITTEN), client)

    assert again["skipped"] == "fresh"
    assert client.messages.create.call_count == 0


def test_the_selector_reads_each_side_whatever_order_the_pair_was_recorded_in() -> None:
    basis = Basis(content_hashes=["hash-z", "hash-a"], coords=["coords-z", "coords-a"])
    entry = build_verdict_entry("zeta", "alpha", "distinct", basis=basis, decided_by="comparator")

    assert select_stale_for_changed_page([entry], "alpha", new_content_hash="hash-a") == {}
    assert select_stale_for_changed_page([entry], "zeta", new_coords="coords-z") == {}


def test_a_twice_unstated_pair_makes_no_call_and_says_so(tmp_path: Path) -> None:
    a, b = _page("page-a", _A), _page("page-b", _B)
    unstated = SimpleNamespace(text=json.dumps(_UNSTATED))
    client = _client(_CONFLICTING)
    client.messages.create.side_effect = None
    client.messages.create.return_value = SimpleNamespace(content=[unstated])
    _record(tmp_path, a, b, client)
    _record(tmp_path, a, b, client)

    third = _record(tmp_path, a, b, client)

    assert third["skipped"] == "unstated"
    assert client.messages.create.call_count == 2


@pytest.mark.parametrize("older_row", [False, True], ids=["body-hashes", "full-text-hashes"])
def test_the_pair_in_the_other_order_is_still_unchanged(tmp_path: Path, older_row: bool) -> None:
    a, b = _page("page-a", _A), _page("page-b", _B)
    _record(tmp_path, a, b, _client(_COMPATIBLE))
    if older_row:
        _store_full_text_hashes(tmp_path, a, b)

    client = _client(_CONFLICTING)
    assert _record(tmp_path, b, a, client)["skipped"] == "fresh"
    assert client.messages.create.call_count == 0


def _answers(*payloads: dict[str, Any]) -> Any:
    """A backend that gives *payloads* in turn, quoting nothing for the pages."""
    client = _client(_CONFLICTING)
    client.messages.create.side_effect = [
        SimpleNamespace(content=[SimpleNamespace(text=json.dumps(p))]) for p in payloads
    ]
    return client


_MISQUOTED_ANSWER = {
    "content_relation": "conflicting",
    "claim_a": "claim of A",
    "claim_b": "claim of B",
    "why_incompatible": "one denies the other",
    "conflicting_passages": ["not on a page", "not on a page either"],
}


@pytest.mark.parametrize(
    "answers",
    [
        (_MISQUOTED_ANSWER, _UNSTATED),
        (_UNSTATED, _MISQUOTED_ANSWER),
        (_MISQUOTED_ANSWER, _MISQUOTED_ANSWER),
    ],
    ids=["misquoted-then-unstated", "unstated-then-misquoted", "misquoted-twice"],
)
def test_a_conflict_either_try_stated_claims_for_is_queued(tmp_path: Path, answers: tuple) -> None:
    a, b = _page("page-a", _A), _page("page-b", _B)
    client = _answers(*answers)
    _record(tmp_path, a, b, client)

    second = _record(tmp_path, a, b, client)

    assert second["outcome"].queue_only is True
    assert _entry(tmp_path).verdict == "contradiction"
    assert _entry(tmp_path).stale is False


def test_a_second_try_that_may_not_run_waits_without_a_call(tmp_path: Path) -> None:
    a, b = _page("page-a", _A), _page("page-b", _B)
    client = _answers(_MISQUOTED_ANSWER)
    _record(tmp_path, a, b, client)

    waiting = _record(tmp_path, a, b, client, may_retry_unshown=False)

    assert waiting["skipped"] == "waiting"
    assert waiting["waiting_for"] == "retry"
    assert client.messages.create.call_count == 1


def _set_aside(root: Path, a: ComparatorPage, b: ComparatorPage) -> None:
    """Leave the pair as one neither try stated claims for."""
    client = _answers(_UNSTATED, _UNSTATED)
    _record(root, a, b, client)
    _record(root, a, b, client)


def _awaiting_a_second_try(root: Path, a: ComparatorPage, b: ComparatorPage) -> None:
    _record(root, a, b, _answers(_MISQUOTED_ANSWER))


_EARLIER = (
    "subject: backups\nclaimed_scope: engineering\n"
    "valid_from: '2020-01-01'\nvalid_until: '2021-01-01'\n"
)


@pytest.mark.parametrize("state", [_set_aside, _awaiting_a_second_try])
@pytest.mark.parametrize(
    "change, ratified",
    [
        ({"coords": _EARLIER}, False),
        ({"extra": _REFINES}, False),
        ({"coords": _OTHER_SUBJECT}, True),
    ],
    ids=["disjoint-dates", "refines", "answered-coordinate"],
)
def test_a_pair_gate_1_can_now_settle_is_not_held_back(
    tmp_path: Path, state: Any, change: dict, ratified: bool
) -> None:
    b = _page("page-b", _B)
    state(tmp_path, _page("page-a", _A), b)
    # The change is to the frontmatter only, so the bodies are those tried.
    a = _page("page-a", _A, **change)

    client = _client(_CONFLICTING)
    again = _record(
        tmp_path,
        a,
        b,
        client,
        may_retry_unshown=False,
        may_reopen_changed=False,
        subject_ratified=ratified,
    )

    assert again["skipped"] is None
    assert again["verdict"] == "distinct"
    assert client.messages.create.call_count == 0
    assert _entry(tmp_path).stale is False


@pytest.mark.parametrize("may_retry", [True, False])
def test_a_failed_comparison_of_a_decided_pair_is_recorded(
    tmp_path: Path, may_retry: bool
) -> None:
    a = _page("page-a", _A)
    _record(tmp_path, a, _page("page-b", _B), _client(_COMPATIBLE))
    client = _client(_CONFLICTING)
    client.messages.create.side_effect = None
    client.messages.create.return_value = SimpleNamespace(
        content=[SimpleNamespace(text="no verdict")]
    )
    b = _page("page-b", _B_REWRITTEN)

    failed = _record(tmp_path, a, b, client)

    assert failed["ok"] is False
    ((pair, (_, hashes)),) = read_failed_attempts(facade_for(tmp_path)).items()
    assert pair == "page-a+page-b"
    assert hashes == sorted((content_hash(a.body), content_hash(b.body)))
    # The verdict itself is untouched.
    assert _entry(tmp_path).verdict == "distinct"
    assert _entry(tmp_path).stale is False


def test_no_failure_is_recorded_without_a_backend(tmp_path: Path) -> None:
    a = _page("page-a", _A)
    _record(tmp_path, a, _page("page-b", _B), _client(_COMPATIBLE))

    _record(tmp_path, a, _page("page-b", _B_REWRITTEN), None)

    assert read_failed_attempts(facade_for(tmp_path)) == {}


@pytest.mark.parametrize(
    "extra",
    [
        "status: contested\ncontradictions_detected: true\n",
        "merge_rejected_with:\n  - elsewhere\n",
        "memory_class: fact\n",
    ],
)
def test_an_older_row_stays_fresh_when_only_added_keys_differ(
    tmp_path: Path, extra: str
) -> None:
    a, b = _page("page-a", _A), _page("page-b", _B)
    _record(tmp_path, a, b, _client(_COMPATIBLE))
    _store_full_text_hashes(tmp_path, a, b)

    client = _client(_CONFLICTING)
    assert _record(tmp_path, a, _page("page-b", _B, extra), client)["skipped"] == "fresh"
    assert client.messages.create.call_count == 0
