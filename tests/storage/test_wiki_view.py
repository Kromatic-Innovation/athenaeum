# SPDX-License-Identifier: Apache-2.0
"""``storage.wiki_view``: a page view over an arbitrary wiki directory (athenaeum#3471)."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.storage import local
from athenaeum.storage.backend import ANY, BackendKeyError, ConflictError


@pytest.fixture
def wiki(tmp_path: Path) -> Path:
    root = tmp_path / "wiki"
    (root / "people").mkdir(parents=True)
    (root / "_schema").mkdir()
    (root / "people" / "ada.md").write_bytes(b"ada\n")
    (root / "top.md").write_bytes(b"top\n")
    (root / "_index.md").write_bytes(b"index\n")
    (root / "_schema" / "types.md").write_bytes(b"- person\n")
    (root / "notes.txt").write_bytes(b"x")
    (root / "_hidden").mkdir()
    (root / "_hidden" / "x.md").write_bytes(b"x")
    return root


def test_bare_dir_lists_pages_only(wiki: Path) -> None:
    view = storage.wiki_view(wiki)
    assert view.exists()
    assert [m.key.name for m in view.pages.list()] == ["people/ada.md", "top.md"]
    assert [m.key.name for m in view.pages.list("people/")] == ["people/ada.md"]
    assert view.pages.read("people/ada.md") == b"ada\n"
    assert view.pages.read("nope.md") is None
    # engine files and the schema directory are not pages
    for name in ("_index.md", "_schema/types.md"):
        with pytest.raises(BackendKeyError):
            view.pages.read(name)


def test_schema_read(wiki: Path) -> None:
    view = storage.wiki_view(wiki)
    assert view.schema.read("types.md") == b"- person\n"
    assert view.schema.read("absent.md") is None


def test_empty_dir(tmp_path: Path) -> None:
    view = storage.wiki_view(tmp_path)
    assert view.exists()
    assert view.pages.list() == []
    assert view.schema.read("types.md") is None


def test_missing_dir(tmp_path: Path) -> None:
    root = tmp_path / "absent"
    view = storage.wiki_view(root)
    assert view.exists() is False
    assert view.pages.list() == []
    assert view.pages.list("people/") == []
    assert view.pages.read("a.md") is None
    assert view.schema.read("types.md") is None
    assert not root.exists()  # reading never creates it


def test_put_into_missing_dir_creates_it(tmp_path: Path) -> None:
    root = tmp_path / "deep" / "absent"
    view = storage.wiki_view(root)
    version = view.pages.put("people/a.md", b"a", expect=None)
    assert isinstance(version, str)
    assert view.exists()
    assert (root / "people" / "a.md").read_bytes() == b"a"


def test_cas_writes(tmp_path: Path) -> None:
    view = storage.wiki_view(tmp_path / "wiki")
    v1 = view.pages.put("a.md", b"one", expect=None)
    with pytest.raises(ConflictError):  # create-only refuses an existing page
        view.pages.put("a.md", b"two", expect=None)
    with pytest.raises(ConflictError):  # a stale / unknown version refuses
        view.pages.put("a.md", b"two", expect="0:0:0:" + "0" * 32)
    assert view.pages.read("a.md") == b"one"
    v2 = view.pages.put("a.md", b"two", expect=v1)
    assert v2 != v1
    assert view.pages.read("a.md") == b"two"
    with pytest.raises(ConflictError):  # v1 is now stale
        view.pages.put("a.md", b"three", expect=v1)
    # a version taken from list is accepted while the page is unchanged
    (listed,) = view.pages.list()
    v3 = view.pages.put("a.md", b"three", expect=listed.version)
    assert view.pages.put("a.md", b"four", expect=v3)
    view.pages.put("a.md", b"five")  # ANY is the default
    assert view.pages.put("a.md", b"six", expect=ANY)
    assert view.pages.read("a.md") == b"six"
    with pytest.raises(ConflictError):  # expect=version on a missing page
        view.pages.put("b.md", b"x", expect=v1)


@pytest.mark.parametrize("dirname", ["foo", "my wiki", "wiki.d", "ünï", "a b/c d"])
def test_directory_name_does_not_matter(tmp_path: Path, dirname: str) -> None:
    root = tmp_path / dirname
    view = storage.wiki_view(root)
    view.pages.put("people/ada.md", b"ada", expect=None)
    (root / "_schema").mkdir()
    (root / "_schema" / "types.md").write_bytes(b"t")
    assert [m.key.name for m in view.pages.list()] == ["people/ada.md"]
    assert view.pages.read("people/ada.md") == b"ada"
    assert view.schema.read("types.md") == b"t"
    assert storage.wiki_view(str(root)).exists()


def test_invalid_names_refused(wiki: Path) -> None:
    view = storage.wiki_view(wiki)
    with pytest.raises(BackendKeyError):
        view.pages.read("../escape.md")
    with pytest.raises(BackendKeyError):
        view.pages.put("/abs.md", b"x")
    with pytest.raises(BackendKeyError):
        view.pages.put("_index.md", b"x")  # not a page name


def test_no_store_registration(
    wiki: Path, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """A view registers no store of its own. Reads never open one, nor does a write
    outside every knowledge root; a write inside one adopts that root's store
    (athenaeum#3225), which is the only registration a view causes."""
    before = local.store_locations()
    for root in (wiki, tmp_path / "absent", tmp_path):
        view = storage.wiki_view(root)
        view.exists()
        view.pages.list()
        view.pages.read("x.md")
        view.schema.read("types.md")
    loose = tmp_path_factory.mktemp("loose")
    storage.wiki_view(loose).pages.put("fresh.md", b"x")
    assert (loose / "fresh.md").read_bytes() == b"x"
    assert local.store_locations() == before
    # and a machine-local kind may still resolve inside the viewed directory
    local._refuse_in_store("probe", wiki / "cache")
    storage.wiki_view(wiki).pages.put("fresh.md", b"x")
    assert [p for p in local.store_locations() if p not in before]  # the adopted root


def test_lazy_names() -> None:
    from athenaeum.storage.wiki_dir import WikiView, wiki_view

    assert storage.wiki_view is wiki_view
    assert storage.WikiView is WikiView
    assert {"wiki_view", "WikiView"} <= set(storage.__all__)
