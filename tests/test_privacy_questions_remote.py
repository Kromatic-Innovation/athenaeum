# SPDX-License-Identifier: Apache-2.0
"""What a remote caller learns from a field or a question about a withheld value (athenaeum#4000).

Every person, organisation, address and number here is invented.
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from athenaeum.storage.loading import load_config
from tests import test_pointer_compare as compare
from tests import test_vault_read_grant as grant
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    MAPPED,
    Model,
    compile_store,
    note,
    page,
    seed,
)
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
    "list_pending_decisions": [{}, {"include_sensitive": True}],
}


def with_field(uid: str, name: str, field: str, value: str) -> str:
    """A note that brings a page with a list in the field *field*, *value* its second item."""
    text = page(uid, "company", name, "They print by hand.")
    return text.replace("---\n\n", f"{field}: {json.dumps(['ext. 4', value])}\n---\n\n", 1)


def written(uid: str, name: str, value: str, where: str) -> str:
    if where == "body":
        return page(uid, "company", name, f"Write to {value}.")
    return with_field(uid, name, "door_line", value)


def told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, guess: str, same_page: bool
) -> dict[str, str]:
    """What a remote caller is told when a page holds a value and somebody noted *guess*.

    No model is sure of anything here.
    """
    upsert = {"company": {"sections": ["Notes"], "union_keys": ["door_line", "side_line"]}}
    config = {**MAPPED, "librarian": {"structured_upsert": upsert}} if where == "field" else MAPPED
    # Both stores have the same path: what is known of the first is not about the second.
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    shutil.rmtree(tmp_path / "cache", ignore_errors=True)
    root = seed(tmp_path / "home" / "store", config)
    uid, name = (UID, "Moss") if where == "field" else (COMPANY_UID, "Larkspur Press")
    held_on = root / "wiki" / (f"{UID}-moss.md" if where == "field" else COMPANY_PAGE)

    def bring(number: int, value: str) -> None:
        if where == "field":
            field = "side_line" if number else "door_line"
            text = with_field(uid, name, field, value)
            if number:  # an update of a page that is there takes sections only
                text = text.split("# Moss")[0] + "## Notes\n\n- A new line.\n"
            note(root, number, text)
            model = Model({})
        else:
            note(root, number, f"{name} moved, note {number}.\n")
            model = Model({}, merge={f"# {name}": f"Letter {number} went to {value}."})
        assert compile_store(root, model, monkeypatch) == 0

    bring(0, HELD[where])
    if same_page:
        bring(1, guess)
        # The guess is on the page, behind a pointer as the first value is.
        text = held_on.read_text(encoding="utf-8")
        assert ("side_line:" if where == "field" else "Letter 1 went to") in text
        assert len(POINTER.findall(text)) == 2 and guess not in text
    else:
        note(root, 1, written("bbbb0002", "Fern", guess, where))
        assert compile_store(root, Model({}), monkeypatch) == 0
        assert len(POINTER.findall(held_on.read_text(encoding="utf-8"))) == 1
    assert questions(root)
    reads = [{"uid": u, "entity_class": "company"} for u in (uid, "bbbb0002")]
    calls = {
        **CALLS,
        "read_entity": [{**r, "include_sensitive": flag} for r in reads for flag in (False, True)],
        "recall": [{"query": f"{name} letter"}, {"query": "Fern"}],
        "enumerate_entities": [
            {"entity_type": "company", "fields": [f], "sort_key": f}
            for f in ("door_line", "side_line")
        ],
    }
    monkeypatch.setattr(compare, "CALLS", calls)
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
    count = 2 if same_page else 1
    assert shown(right["read_entity 0"]).count("contact-details — value withheld]") >= count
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

    # The queue names the page and never the value to a caller over HTTP; the page gives it.
    for flag in (False, True):
        (item,) = listed(grant.ALICE, include_sensitive=flag)["items"]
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
