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
from athenaeum.storage import erase_file, local, redact_file
from athenaeum.storage.facade import open_store
from athenaeum.storage.runlock import RunLock
from tests.coordinate_undo_support import ID_A, answer, meta_of, scope, two_pages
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
