# SPDX-License-Identifier: Apache-2.0
"""The earlier values of a coordinate answer are page content (athenaeum#4359).

They are kept in the undo area only, and erasing the page removes them.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum.coordinate_undo import challenge_answer
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import erase_file, local, put_undo_for_path, read_undo, redact_file
from athenaeum.storage.facade import open_store
from athenaeum.storage.runlock import RunLock
from tests.coordinate_undo_support import ID_A, UID_A, answer, meta_of, scope, two_pages
from tests.storage.facade_support import _store_locations  # noqa: F401

MARKER = "private/marker-earlier-value"


@pytest.fixture(autouse=True)
def _owner() -> Any:
    with acting_as(Caller.system("cli")):
        yield


def _holding(base: Path) -> list[str]:
    return sorted(
        p.relative_to(base).as_posix()
        for p in base.rglob("*")
        if p.is_file() and MARKER.encode() in p.read_bytes()
    )


@pytest.fixture(params=["git", "files"])
def answered(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Any, Path, Path, Path, str]:
    """A store in which an answer has replaced MARKER on page A."""
    root = tmp_path / "knowledge"
    config: dict[str, Any] = {}
    if request.param == "git":
        root.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "develop", str(root)], check=True)
    else:
        config = {"storage": {"history": "none"}}
    store = open_store(config, root, create=True)
    a, _b = two_pages(store, a={"claimed_scope": MARKER})
    with RunLock(root) as lock:
        answer_id = answer(store, lock, scope("launch/alpha", "launch/beta"))
    return store, root, local.cache_root(None), a, answer_id


def test_the_earlier_value_is_in_the_undo_area_and_nowhere_else(answered: Any) -> None:
    _store, root, cache, _a, _answer_id = answered
    assert _holding(root) == []
    held = _holding(cache)
    assert held and all(name.startswith("undo/") for name in held)
    assert all((cache / name).stat().st_mode & 0o077 == 0 for name in held)


@pytest.mark.parametrize("how", ["erase", "redact"])
def test_erasing_or_redacting_the_page_removes_the_earlier_value(answered: Any, how: str) -> None:
    store, root, cache, a, answer_id = answered
    if how == "erase":
        erase_file(a)
    else:
        redact_file(a, a.read_bytes())
    assert _holding(cache) == [] and _holding(root) == []
    with RunLock(root) as lock:
        values = challenge_answer(store, answer_id, lock=lock)["values"]
    assert [item["page"] for item in values["kept"]] == [ID_A]
    assert _holding(root) == []


def test_a_challenge_puts_the_value_on_the_page_and_nowhere_else(answered: Any) -> None:
    store, root, _cache, a, answer_id = answered
    with RunLock(root) as lock:
        challenge_answer(store, answer_id, lock=lock)
    assert meta_of(a)["claimed_scope"] == MARKER
    assert _holding(root) == [f"wiki/{ID_A}.md"]


@pytest.mark.parametrize("how", ["erase", "redact"])
@pytest.mark.parametrize("back", [False, True])
def test_a_page_redacted_under_another_name_does_not_get_the_value_back(
    answered: Any, how: str, back: bool
) -> None:
    store, root, cache, a, answer_id = answered
    moved = a.rename(a.with_name("moved.md"))
    if how == "erase":
        erase_file(moved)
    else:
        redact_file(moved, moved.read_bytes())
        if back:
            moved.rename(a)
    assert _holding(cache) == []
    with RunLock(root) as lock:
        values = challenge_answer(store, answer_id, lock=lock)["values"]
    assert values["status"] == "partial" and _holding(root) == []


def test_redacting_one_page_leaves_the_copies_of_another(answered: Any) -> None:
    store, root, cache, a, _answer_id = answered
    other = a.with_name("page-b.md")
    assert not redact_file(other, other.read_bytes()) == ""
    assert _holding(cache)


def test_erasing_through_the_store_removes_a_copy_filed_under_another_name(answered: Any) -> None:
    store, root, cache, a, _answer_id = answered
    moved = a.rename(a.with_name("moved.md"))
    ref = store.ref_for_path(moved)
    store.erase(ref, uid=UID_A)
    assert _holding(cache) == []


def test_a_raw_note_that_carries_the_uid_keeps_its_copy(answered: Any) -> None:
    """It is another object: its copy also says that athenaeum took the note away."""
    store, root, _cache, a, _answer_id = answered
    note = root / "raw" / "mail" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_text(f"---\nuid: {UID_A}\n---\nA note.\n", encoding="utf-8")
    undo_id = put_undo_for_path(store, note)
    erase_file(a)
    assert read_undo(undo_id)


def test_erasing_one_of_two_pages_with_one_uid_says_what_it_removed(
    answered: Any, caplog: pytest.LogCaptureFixture
) -> None:
    store, _root, _cache, a, _answer_id = answered
    twin = a.with_name("twin.md")
    twin.write_bytes(a.read_bytes())
    put_undo_for_path(store, twin)
    with caplog.at_level("WARNING"):
        erase_file(a)
    assert "twin.md" in caplog.text and MARKER not in caplog.text
