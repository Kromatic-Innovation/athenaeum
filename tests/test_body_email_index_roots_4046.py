# SPDX-License-Identifier: Apache-2.0
"""The body-address index is one file per knowledge root (athenaeum#4046)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum._cmd_index import cmd_registry
from athenaeum.registry import body_email_index_state, lookup_body_email
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import facade_for, local

ADDRESS = "shared@example.org"


def _root(tmp_path: Path, name: str, uid: str) -> Path:
    wiki = tmp_path / name / "wiki"
    wiki.mkdir(parents=True)
    (wiki / f"{uid}-page.md").write_text(
        f"---\nuid: {uid}\nname: {name}\ntype: person\n---\n\nWrite to {ADDRESS}.\n",
        encoding="utf-8",
    )
    return tmp_path / name


def _build(root: Path) -> None:
    assert cmd_registry(argparse.Namespace(path=root, out=None, stdout=False)) == 0


def _lookup(root: Path, **kwargs: Any) -> list[str]:
    return lookup_body_email(facade_for(root), ADDRESS, **kwargs)


def _old_file(body: str = '{"version": 1, "addresses": {}}') -> Path:
    path = local.state("body_email_index_unkeyed").path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


@pytest.mark.parametrize("order", [("one", "two"), ("two", "one")])
def test_each_root_finds_its_own_page_whatever_the_build_order(
    tmp_path: Path, order: tuple[str, str]
) -> None:
    roots = {"one": _root(tmp_path, "one", "aaaa0001"), "two": _root(tmp_path, "two", "bbbb0002")}
    for name in order:
        _build(roots[name])
    assert _lookup(roots["one"]) == ["aaaa0001"]
    assert _lookup(roots["two"]) == ["bbbb0002"]


def test_a_symlinked_spelling_of_the_root_reads_the_same_index(tmp_path: Path) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _build(root)
    link = tmp_path / "linked"
    link.symlink_to(root)
    assert _lookup(link) == ["aaaa0001"]


def test_an_upgraded_machine_rebuilds_and_leaves_the_old_file(tmp_path: Path) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    other = json.dumps({"version": 1, "addresses": {"not": [["cccc0003", "x.md"]]}})
    old = _old_file(other)
    assert _lookup(root) == ["aaaa0001"]
    assert body_email_index_state(root / "wiki").get() is not None
    assert old.read_text(encoding="utf-8") == other


def test_without_any_index_file_nothing_is_built(tmp_path: Path) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    assert _lookup(root) == []
    assert body_email_index_state(root / "wiki").get() is None


def test_a_caller_other_than_the_owner_does_not_save_the_rebuild(tmp_path: Path) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _old_file()
    with acting_as(RequestContext.system("serve")):
        assert _lookup(root) == ["aaaa0001"]
    assert body_email_index_state(root / "wiki").get() is None


def test_a_rebuild_that_cannot_be_saved_still_answers_once_for_a_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _old_file()

    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError("read-only cache")

    monkeypatch.setattr(local.State, "put", refuse)
    window: dict[str, Any] = {}
    assert _lookup(root, sidecar_cache=window) == ["aaaa0001"]
    assert window["addresses"]
