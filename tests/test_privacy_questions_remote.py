# SPDX-License-Identifier: Apache-2.0
"""What a remote caller learns from a field or a question about a withheld value (athenaeum#4000).

Every person, organisation, address and number here is invented.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.storage.loading import load_config
from tests import test_pointer_compare as compare
from tests import test_vault_read_grant as grant
from tests.privacy_support import MAPPED, Model, compile_store, note, page, seed
from tests.test_pointer_compare import POINTER, ask, reading, replies, serve, shown
from tests.test_privacy_questions import UID, questions

# The fixtures of a network server whose caller the test chooses.
_no_ambient_serve_auth_env = compare._no_ambient_serve_auth_env
_fresh_rights = compare._fresh_rights
issuer = compare.issuer
knowledge = compare.knowledge

HELD = {"field": "+1 415 555 0134", "body": "desk@mossreed.example.com"}
WRONG = {"field": "+1 415 555 0199", "body": "door@mossreed.example.com"}
CALLS = {
    "read_entity": [
        {"uid": uid, "entity_class": "company", "include_sensitive": flag}
        for uid in (UID, "bbbb0002")
        for flag in (False, True)
    ],
    "enumerate_entities": [
        {"entity_type": "company", "fields": ["door_line"], "sort_key": "door_line"}
    ],
    "recall": [{"query": "Moss door line"}, {"query": "Fern"}],
    "list_pending_decisions": [{}, {"include_sensitive": True}],
}


def written(uid: str, name: str, value: str, where: str) -> str:
    if where == "body":
        return page(uid, "company", name, f"Write to {value}.")
    text = page(uid, "company", name, "They print by hand.")
    return text.replace("---\n\n", f"door_line: {json.dumps(['ext. 4', value])}\n---\n\n", 1)


def told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, guess: str, same_page: bool
) -> dict[str, str]:
    """What a remote caller is told when a page holds a value and somebody noted *guess*."""
    root = seed(tmp_path / "home" / "store", MAPPED)
    note(root, 0, written(UID, "Moss", HELD[where], where))
    assert compile_store(root, Model({}), monkeypatch) == 0
    if same_page:
        merge = {"# Moss": f"Write to {guess}."}
        note(root, 1, f"Moss wrote again. Write to {guess}.\n")
        assert compile_store(root, Model({}, merge=merge), monkeypatch) == 0
    else:
        note(root, 1, written("bbbb0002", "Fern", guess, where))
        assert compile_store(root, Model({}), monkeypatch) == 0
    assert questions(root)
    monkeypatch.setattr(compare, "CALLS", CALLS)
    found = replies(serve(root))
    (tmp_path / "home").rename(tmp_path / f"done-{guess[-4:]}{guess[:4]}")
    return found


@pytest.mark.parametrize("where", ["field", "body"])
@pytest.mark.parametrize("same_page", [False, True], ids=["other-page", "same-page"])
def test_a_right_and_a_wrong_guess_read_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, same_page: bool
) -> None:
    right = told(tmp_path, monkeypatch, where, HELD[where], same_page)
    wrong = told(tmp_path, monkeypatch, where, WRONG[where], same_page)
    assert {"read_entity 0", "list_pending_decisions 0", "list_pending_questions 0"} <= set(right)
    assert "[sensitive:contact-details — value withheld]" in shown(right["read_entity 0"])
    assert {k for k in right if right[k] != wrong[k]} == set()
    everything = "".join([*right.values(), *wrong.values()])
    assert not POINTER.search(everything) and HELD[where] not in everything


def _forget_open_stores() -> None:
    """A server is a process of its own: it does not share the store the compile had open."""
    import gc

    from athenaeum import store_rights
    from athenaeum.storage import facade

    store_rights.reset_run_rights()
    for kept in (facade._RETAINED, facade._DESCRIBED, facade._FORGOTTEN):
        kept.clear()
    gc.collect()


@pytest.mark.parametrize("where", ["field", "body"])
def test_a_caller_with_the_right_gets_the_values_and_nobody_else(
    tmp_path: Path, issuer: Any, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    config = copy.deepcopy(grant.CONFIG)
    config["storage"]["history"] = "none"
    del config["storage"]["routes"][1]  # else a contact value can also be in the other vault
    root = seed(tmp_path / "store", config)
    note(root, 0, written(UID, "Moss", HELD[where], where))
    assert compile_store(root, Model({}), monkeypatch) == 0
    declared = root / "vault_a" / "_store" / "access.yaml"
    declared.parent.mkdir(parents=True, exist_ok=True)
    declared.write_text(grant._declaration(grant.ALICE))
    _forget_open_stores()
    monkeypatch.setattr(grant, "CONFIG", load_config(root))
    served = grant._Served(root, issuer, monkeypatch)

    def listed(principal: Any, **arguments: Any) -> dict[str, Any]:
        found: dict[str, Any] = json.loads(
            served.call(principal, "list_pending_decisions", **arguments)
        )
        return found

    (item,) = listed(grant.ALICE, include_sensitive=True)["items"]
    assert item["withheld_values"] == [HELD[where]]
    (item,) = listed(grant.ALICE)["items"]
    assert "withheld_values" not in item and HELD[where] not in json.dumps(item)
    assert HELD[where] in reading(served, grant.ALICE, UID, "company")[1]
    for other in (grant.BOB, grant.NOBODY, None):
        for flag in (False, True):
            page_of = listed(other, include_sensitive=flag)
            assert page_of["items"] == [] and page_of["total"] == 0
        for reply in reading(served, other, UID, "company"):
            assert HELD[where] not in reply and "contact-details — value withheld]" in reply
            assert not POINTER.search(reply)


def test_the_owner_on_this_machine_is_shown_the_question_and_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "store", {})
    note(root, 0, written(UID, "Moss", HELD["field"], "field"))
    assert compile_store(root, Model({}), monkeypatch) == 0
    server = serve(root, sensitive_reads=None)
    assert "Is the value kept off the page Moss" in ask(server, "list_pending_questions")
    assert HELD["field"] not in ask(server, "list_pending_decisions")
    assert HELD["field"] in ask(server, "list_pending_decisions", include_sensitive=True)
