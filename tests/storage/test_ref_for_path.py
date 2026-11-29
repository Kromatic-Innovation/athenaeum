# SPDX-License-Identifier: Apache-2.0
"""``ref_for_path``: a lexical map from a path to a Ref (athenaeum#3237)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME, Ref
from tests.storage.facade_support import _store_locations, as_owner, facade  # noqa: F401

pytestmark = pytest.mark.usefixtures("as_owner")


@pytest.fixture
def store(tmp_path: Path):  # type: ignore[no-untyped-def]
    return facade(tmp_path)


def test_every_namespace_of_the_knowledge_root_maps(store, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    root = tmp_path / "knowledge"
    cases = {
        "wiki/a.md": ("pages", "a.md"),
        "wiki/sub/a.md": ("pages", "sub/a.md"),
        "wiki/_pending_questions.md": ("queue", "_pending_questions.md"),
        "wiki/_audit.jsonl": ("ledgers", "_audit.jsonl"),
        "wiki/_manifest.json": ("state", "_manifest.json"),
        "wiki/_schema/x.md": ("config", "wiki/_schema/x.md"),
        "athenaeum.yaml": ("config", "athenaeum.yaml"),
        "wiki/_quarantine/q.md": ("quarantine", "q.md"),
        "raw/in/x.txt": ("raw", "in/x.txt"),
        "registry.json": ("state", "registry.json"),
    }
    for relative, (namespace, name) in cases.items():
        ref = store.ref_for_path(root / relative)
        assert ref == Ref(namespace, name, None, DEFAULT_ADAPTER_NAME), relative


def test_a_surface_root_inside_the_knowledge_root_wins_by_longest_match(
    store, tmp_path: Path
) -> None:  # type: ignore[no-untyped-def]
    ref = store.ref_for_path(tmp_path / "knowledge" / "excluded" / "p.md")
    assert ref == Ref("pages", "p.md", None, "excluded")
    # and the ref reaches that location, not the wiki
    store.pages.put("p.md", b"x", location="excluded")
    assert store.read(ref) == b"x"


def test_a_path_is_normalised_lexically(store, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    root = tmp_path / "knowledge"
    assert store.ref_for_path(os.fspath(root) + "/wiki/./sub/../a.md").name == "a.md"


@pytest.mark.parametrize(
    "bad",
    [
        "relative/wiki/a.md",
        "/somewhere/else/a.md",
        "KNOWLEDGE",  # the root itself (filled in below)
        "KNOWLEDGE/wiki/_notes.txt",  # in no namespace
        "KNOWLEDGE/wiki/../../escape.md",
        "KNOWLEDGE/nope/a.md",
    ],
)
def test_a_path_that_maps_nowhere_is_refused(store, tmp_path: Path, bad: str) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError):
        store.ref_for_path(bad.replace("KNOWLEDGE", os.fspath(tmp_path / "knowledge")))


def test_it_never_touches_the_filesystem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = facade(tmp_path)

    def boom(*a: object, **k: object) -> None:
        raise AssertionError("the filesystem was touched")

    for name in ("stat", "lstat", "open", "listdir", "scandir", "readlink"):
        monkeypatch.setattr(os, name, boom)
    monkeypatch.setattr(os.path, "realpath", boom)
    monkeypatch.setattr(os.path, "exists", boom)
    monkeypatch.setattr(os.path, "isdir", boom)
    monkeypatch.setattr(Path, "resolve", boom)
    monkeypatch.setattr(Path, "stat", boom)
    ref = store.ref_for_path(os.fspath(tmp_path / "knowledge" / "wiki" / "not-there.md"))
    assert ref.name == "not-there.md"
