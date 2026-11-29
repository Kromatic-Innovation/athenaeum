# SPDX-License-Identifier: Apache-2.0
"""A page view over an arbitrary wiki directory (athenaeum#3471).

:func:`wiki_view` wraps a bare ``wiki_root`` (the directory the schema modules
take today, whatever it is called, present or not) in a :class:`WikiView`:

``pages.list(prefix)``   every page under the directory, as :class:`Meta`
``pages.read(name)``     the page bytes, or ``None`` when there is no such page
``pages.put(name, data, expect=...)``  compare-and-swap write, returns the new version
``schema.read(name)``    a file under ``<wiki_root>/_schema/``, or ``None``
``exists()``             whether the directory exists

A *page* is what ``wiki/`` calls a page in the knowledge-root layout: a ``.md``
file with no ``_``- or ``.``-prefixed path segment, so ``_index.md``, the other
``_*`` engine files and everything under ``_schema/`` are not pages. A page name
is its path under the directory, ``people/ada.md``. A schema name is its path
under ``_schema/``, ``types.md``. Addressing is lexical: names are joined onto
whatever directory was passed, so ``foo/`` and ``my wiki/`` work as well as
``wiki/``. A page name that is not a page (``_index.md``) or not a valid key
(empty, absolute, ``..``) raises
:class:`~athenaeum.storage.backend.BackendKeyError`.

``put`` follows the backend: ``expect=None`` creates and refuses when the page
exists, ``expect=<version>`` replaces only the version named (a version from
``list`` or from an earlier ``put``), ``expect=ANY`` (the default) writes
unconditionally; a refusal raises
:class:`~athenaeum.storage.backend.ConflictError`. Unlike the store facade, which
returns a mapping of location to version, ``put`` here returns the one version.
A missing directory is created by ``put``, as the files backend creates the
parents of any key it writes.

A view does not register a store location
(:func:`athenaeum.storage.local.register_store_location`), so building or using
one never makes a machine-local kind refuse a path.

The module is ``wiki_dir`` and not ``wiki_view`` so that ``storage.wiki_view``
stays the function once the module has been imported.

Layering: tier 3 storage. :mod:`athenaeum.storage.backend` and
:mod:`athenaeum.storage.backends.files` only.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from athenaeum.storage.backend import (
    ANY,
    Key,
    Meta,
    NotFoundError,
    logical_name,
)
from athenaeum.storage.backends.files import (
    FilesBackend,
    NamespaceLayout,
    wiki_class,
)

__all__ = ["WikiView", "wiki_view"]

_PAGES = "pages"
_SCHEMA = "schema"
_SCHEMA_DIR = "_schema"
_PAGE_SIZE = 1000


def _is_page(name: str) -> bool:
    return wiki_class(logical_name(name)) == "pages"


def _descend_page_dirs(directory: str) -> bool:
    return not any(s.startswith(("_", ".")) for s in directory.split("/"))


#: The layout of a view: the directory itself holds the pages, ``_schema/`` the schema files.
_LAYOUT = {
    _PAGES: NamespaceLayout("", _is_page, _descend_page_dirs),
    _SCHEMA: NamespaceLayout(_SCHEMA_DIR),
}


@dataclass(frozen=True)
class _Pages:
    _backend: FilesBackend

    def list(self, prefix: str = "") -> list[Meta]:
        """Pages whose name starts with *prefix*, sorted by name; ``[]`` for a missing directory."""
        items: list[Meta] = []
        after: str | None = None
        while True:
            page = self._backend.list(_PAGES, prefix, after=after, limit=_PAGE_SIZE)
            items.extend(page.items)
            if page.next is None:
                return items
            after = page.next

    def read(self, name: str) -> bytes | None:
        """The page's bytes, or ``None`` when there is no such page."""
        try:
            return self._backend.read(Key(_PAGES, name))
        except NotFoundError:
            return None

    def put(self, name: str, data: bytes, *, expect: str | None | object = ANY) -> str:
        """Write a page and return its new version (see the module docstring for *expect*)."""
        return self._backend.put(Key(_PAGES, name), data, expect=expect)


@dataclass(frozen=True)
class _Schema:
    _backend: FilesBackend

    def read(self, name: str) -> bytes | None:
        """The bytes of ``_schema/<name>``, or ``None`` when there is no such file."""
        try:
            return self._backend.read(Key(_SCHEMA, name))
        except NotFoundError:
            return None


class WikiView:
    """Pages and schema files of one wiki directory (see the module docstring)."""

    def __init__(self, wiki_root: str | os.PathLike[str]) -> None:
        self._root = Path(wiki_root)
        backend = FilesBackend(self._root, _LAYOUT)
        self.pages = _Pages(backend)
        self.schema = _Schema(backend)

    @property
    def root(self) -> Path:
        return self._root

    def exists(self) -> bool:
        """Whether the directory exists."""
        return self._root.is_dir()


def wiki_view(wiki_root: str | os.PathLike[str]) -> WikiView:
    """A :class:`WikiView` over *wiki_root*, which need not exist and registers nothing."""
    return WikiView(wiki_root)
