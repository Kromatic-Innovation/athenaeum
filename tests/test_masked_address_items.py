# SPDX-License-Identifier: Apache-2.0
"""A queue item that names an address half masked is for those who may read contact details.

Every person, organisation and address is invented.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.calibration import ATTRIBUTION_TIER_NAME, sample_tier_decision
from athenaeum.cli import main
from athenaeum.pii import has_masked_address, mask_contact_address
from athenaeum.queue_access import NotToldRemotely
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    PRIVATE_EMAIL,
    compile_store,
    opened,
    page,
    seed,
)
from tests.test_note_rights import THIRD_PAGE, THIRD_UID, _ask, _Reader, _serve

V = PRIVATE_EMAIL
#: An address on nobody's record. Its first part names Ada Quill.
NEW = "ada.quill@new.example.net"
MASKED = mask_contact_address(NEW)
LISTS = ("list_pending_questions", "list_pending_decisions", "list_pending_merges", "queue_digest")


def _store(root: Path) -> Path:
    config = json.loads(json.dumps(MAPPED))
    config["librarian"] = {
        "attribution": {"mode": "enforce", "escalate": True},
        "reasoning_tier_auditing_enabled": True,
    }
    pages = {
        PERSON_PAGE: page(PERSON_UID, "person", "Ada Quill"),
        COMPANY_PAGE: page(COMPANY_UID, "company", "Larkspur Press"),
        THIRD_PAGE: page(THIRD_UID, "person", "Cal Rook"),
    }
    seed(root, config, pages=pages)
    (root / "vault").mkdir()
    (root / "vault" / f"{PERSON_UID}-ada-quill-contact.md").write_text(
        f"---\nuid: {PERSON_UID}\ntype: pii\nname: Ada Quill\nemails:\n- {V}\n---\n"
    )
    return root


#: A note of the owner's, what the classifier finds in it, and what is added to a page.
SUSPECTS: dict[str, tuple[str, list[dict[str, Any]], dict[str, str]]] = {
    "an address in a text": (
        f"Cal Rook can be reached at {NEW}.",
        [{"candidate_uid": THIRD_UID}],
        {"# Cal": f"Reach him at {NEW}."},
    ),
    "the sender of a note": (
        f"---\ncorrespondent_email: {NEW}\ncorrespondent_name: Bo Lark\n---\nBo Lark is well.",
        [{"name": "Bo Lark"}],
        {},
    ),
}


def _suspect(root: Path, kind: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """A compile that is told an address is one person's and finds it names another."""
    text, found, merge = SUSPECTS[kind]
    _ask(_serve(root, remote=False), "remember", content=text)
    model = _Reader(found, merge, text.splitlines()[-1])
    model.verdicts = {NEW: "match"}
    assert compile_store(root, model, monkeypatch) == 0
    (record,) = (root / "vault" / "_attribution" / "suspects").glob("*.md")
    return record.stem


def _lists(root: Path, **caller: Any) -> dict[str, str]:
    server = _serve(root, **caller)
    return {tool: _ask(server, tool) for tool in LISTS}


def _tells(replies: dict[str, str]) -> list[str]:
    return [tool for tool, reply in replies.items() if "***" in reply or "Attribution" in reply]


@pytest.mark.parametrize("kind", list(SUSPECTS))
def test_the_question_about_a_suspect(
    tmp_path: Path,
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _store(tmp_path / "store")
    before = _lists(root)
    suspect = _suspect(root, kind, monkeypatch)
    assert _tells(_lists(root)) == []
    assert _tells(_lists(root, sensitive_reads=True)) == []  # nobody signed in
    # Nor does a total say that there is a question.
    after = _lists(root)
    assert after["list_pending_questions"] == before["list_pending_questions"]
    assert after["list_pending_decisions"] == before["list_pending_decisions"]
    totals = [
        {k: v for k, v in json.loads(each["queue_digest"]).items() if k.endswith("_total")}
        for each in (before, after)
    ]
    assert totals[0] == totals[1] and totals[0]

    owner = _lists(root, remote=False)
    assert MASKED in owner["list_pending_questions"] and MASKED in owner["queue_digest"]
    capsys.readouterr()
    assert main(["attribution", "show", suspect, "--path", str(root)]) == 0
    assert NEW in capsys.readouterr().out
    place = ["attribution", "place", suspect, "--as", f"merge:{PERSON_UID}", "--path", str(root)]
    assert main(place) == 0

    # The answer is a proposal to merge the two pages, whose reason names the address too.
    assert MASKED in _ask(_serve(root, remote=False), "list_pending_merges")
    assert _tells(_lists(root)) == []


def test_the_question_about_a_correspondent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path / "store")
    text = (
        "---\ncorrespondent_email: gil.fen@far.example.com\ncorrespondent_name: Gil Fen\n---\n"
        "Bo Lark likes marmalade.\n"
    )
    _ask(_serve(root, remote=False), "remember", content=text)
    model = _Reader([{"name": "Bo Lark"}], {}, "marmalade")
    assert compile_store(root, model, monkeypatch) == 0
    assert "g***@far.example.com" in _ask(_serve(root, remote=False), "list_pending_questions")
    assert _tells(_lists(root)) == []


def test_an_audit_of_a_placement(tmp_path: Path) -> None:
    root = _store(tmp_path / "store")
    with opened(root) as store:
        found = sample_tier_decision(
            store,
            tier=ATTRIBUTION_TIER_NAME,
            verdict="own",
            proposal_id="p1",
            reason=f"held-elsewhere placement of {MASKED} -> 'own' on {THIRD_UID}",
            config={"librarian": {"audit_sample_rate_attribution": 1.0}},
            uids=[THIRD_UID],
        )
    assert found is not None
    assert MASKED in _ask(_serve(root, remote=False), "list_pending_decisions")
    assert _tells(_lists(root)) == []


def test_a_caller_who_may_read_contact_details_is_told(tmp_path: Path) -> None:
    root = _store(tmp_path / "store")
    items: list[dict[str, Any]] = [
        {"type": kind, "summary": f"About {MASKED}."} for kind in ("question", "merge", "audit")
    ]
    with opened(root) as store:
        assert not any(map(NotToldRemotely(store, values=lambda _rule: True), items))
        assert all(map(NotToldRemotely(store), items))


@pytest.mark.parametrize(
    ("text", "masked"),
    [
        (f"Cal Rook / {MASKED}", True),
        (f"for {mask_contact_address('+44 20 7946 0958')} headed", True),
        (f"({mask_contact_address('020 7946 0958')})", True),
        ("***@home.example.com", True),
        ("Seea***@home.example.com", True),
        ("_a***@home.example.com_", True),
        ("**a***@home.example.com**", True),
        ("a***@[192.0.2.7]", True),
        (mask_contact_address("*ada@home.example.com"), True),
        ("This is ***very*** good.", False),
        ("Call at 9 ***now***", False),
        ("---\n***\nNext.", False),
        (V, False),
    ],
)
def test_what_counts_as_a_masked_address(text: str, masked: bool) -> None:
    assert has_masked_address(text) is masked


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("remote", [False, True], ids=["the owner's note", "a remote note"])
def test_a_question_whose_text_is_in_a_private_store(
    tmp_path: Path, remote: bool, batch: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.page_labels import PUBLIC_REF_PREFIX

    root = _store(tmp_path / "store")
    before = _lists(root)
    config = json.loads(json.dumps(MAPPED))
    rule = {"name": "people", "select": {"page_type": "person"}, "to": {"store": "vault"}}
    config["privacy"] = {"rules": [rule]}
    (root / "athenaeum.yaml").write_text(json.dumps(config), encoding="utf-8")
    text = "Gil Fen likes tea, and gil@far.example.com likes marmalade."
    _ask(_serve(root, remote=remote), "remember", content=text)
    found = [
        {"name": "Gil Fen", "entity_type": "person"},
        {"name": "gil@far.example.com", "entity_type": "company"},
    ]
    assert compile_store(root, _Reader(found, {}, "marmalade"), monkeypatch, batch=batch) == 0

    asked = json.loads(_ask(_serve(root, remote=False), "list_pending_questions"))["items"]
    assert [one["source"].startswith(PUBLIC_REF_PREFIX) for one in asked] == [True]
    after = _lists(root)
    for tool in ("list_pending_questions", "list_pending_decisions", "list_pending_merges"):
        assert after[tool] == before[tool]
    assert "private" not in after["queue_digest"]
