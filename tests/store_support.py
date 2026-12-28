# SPDX-License-Identifier: Apache-2.0
"""A real files-backed store over any directory a test names (athenaeum#4116).

``storage.as_store`` refuses a path (athenaeum#3919): a test that needs a store over a
scratch folder opens one here, or builds one nobody else can find with
:func:`unopened_store`.

The store is opened the way the ``store`` fixture in ``tests/conftest.py`` opens one
(athenaeum#3898): ``storage.open_facade({"storage": {"history": "none"}}, root,
create=True)`` inside ``acting_as(RequestContext.system("cli"))``. The caller is ``cli``
because ``system("test")`` is not a known system caller and is denied every write.

An opened store is registered: a lookup of its root by path (``facade_for(root)``) finds
it until it is closed with ``storage.close_facade``. :class:`StoreOpener` (the ``open_test_store``
fixture) closes every store it opened at teardown.

What opening a store changes, against :func:`unopened_store`:

* ``create=True`` makes the store's surface directories, ``<root>/excluded/`` with the
  default config. It writes no marker file, and ``wiki/`` and ``raw/`` are made only by
  the first write into them. A test that lists *root* or asserts nothing was written
  there either opens the store over a directory beside the one it lists, or leaves
  ``excluded`` out of the listing.
* The root is a declared store location until the test ends: a machine-local folder (a
  cache, a home or a ``.claude`` directory) inside it is refused with ``LocalRefusal``.
  Put those under ``tmp_path_factory.mktemp(...)`` or beside the root.
* A path lookup inside the root now finds this store, so a function the test calls with
  a path under the root reads and writes through it, as production code does.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.request_context import RequestContext
from athenaeum.storage.backends.files import KNOWLEDGE_ROOT_LAYOUT
from athenaeum.storage.facade import Resolved, StorageFacade
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME
from tests.reader_support import facade_over

#: The directory names that stand for a store's default location, by the old parameter.
_LOCATION_DIRECTORIES = ("wiki", "raw")


def open_test_store(root: Path) -> StorageFacade:
    """A real files-backed store over *root*, opened as the ``store`` fixture opens one.

    The caller closes it with ``storage.close_facade``; :func:`scratch_store` and the
    ``open_test_store`` fixture do that for you.
    """
    with storage.acting_as(RequestContext.system("cli")):
        return storage.open_facade({"storage": {"history": "none"}}, root, create=True)


@contextmanager
def scratch_store(root: Path) -> Iterator[StorageFacade]:
    """:func:`open_test_store` over *root*, closed when the block ends."""
    facade = open_test_store(root)
    try:
        yield facade
    finally:
        storage.close_facade(facade)


def unopened_store(root: Path) -> StorageFacade:
    """A usable store over *root* that owns nothing: no lookup of a path finds it.

    For a test that pins which code opens the first live store on a root: the store it
    hands in must not be the one that binds the writes under test. It is built
    directly over the root's own layout, with no surfaces, and closed at once
    (``storage.close_facade`` leaves the object usable by whoever holds it).
    """
    facade = facade_over(root, KNOWLEDGE_ROOT_LAYOUT)
    storage.close_facade(facade)
    return facade


def queue_store(queue: Path) -> StorageFacade:
    """The store of the knowledge root whose ``wiki/`` holds the queue file *queue*.

    What a ``write_pending_merge`` / ``revalidate_pending_merges`` caller passes as
    ``store=`` (athenaeum#3919).
    """
    return storage.facade_for(location_root(Path(queue).parent))


def location_root(directory: Path) -> Path:
    """The store root whose default location *directory* (a ``wiki/`` or ``raw/``) is.

    Raises ``ValueError`` for any other directory: an opened store's default location
    always keeps its wiki and raw files in ``<root>/wiki`` and ``<root>/raw``, so a
    directory with another name is not one a real store can stand for.
    """
    directory = Path(directory)
    if directory.name not in _LOCATION_DIRECTORIES:
        raise ValueError(
            f"{os.fspath(directory)!r} is not a wiki/ or raw/ directory; open a store over "
            "its parent only when it is one"
        )
    return directory.parent


class StoreOpener:
    """Opens real test stores and closes them all at teardown (the ``open_test_store`` fixture).

    Calling it with a root opens a store over that root, once: a second call with the
    same directory returns the same store. :meth:`for_directory` gives the store and
    location a ``wiki/`` or ``raw/`` directory stands for.
    """

    def __init__(self) -> None:
        self._opened: dict[str, StorageFacade] = {}

    def __call__(self, root: Path) -> StorageFacade:
        key = os.path.realpath(os.fspath(root))
        facade = self._opened.get(key)
        if facade is None:
            facade = open_test_store(Path(root))
            self._opened[key] = facade
        return facade

    def for_directory(self, directory: Path) -> Resolved:
        """The store over *directory*'s parent and its default location.

        A store over ``root``, whose default location keeps its wiki in ``root / "wiki"``
        and its raw files in ``root / "raw"``.
        """
        return Resolved(self(location_root(directory)), DEFAULT_ADAPTER_NAME)

    def close(self) -> None:
        """Close every store this opener opened."""
        for facade in self._opened.values():
            storage.close_facade(facade)
        self._opened.clear()


#: Stores :func:`wiki_index` and :func:`root_store` opened, closed after each test by
#: ``tests/conftest.py``.
_INDEX_STORES: list[StorageFacade] = []


def _live_store_over(root: Path) -> StorageFacade | None:
    """The store a test already holds open over *root* (the ``store`` fixture's), if any."""
    from athenaeum.storage import facade as facade_module

    text = os.path.abspath(os.fspath(root))
    with facade_module._RETAINED_LOCK:
        live = sorted(facade_module._OPEN_FACADES, key=lambda f: f._serial, reverse=True)
    for candidate in live:
        if facade_module._is_root_of(candidate, text):
            return candidate
    return None


def wiki_index(
    wiki: Path,
    surfaces: object = (),
    *,
    reader: object,
) -> object:
    """``storage.load_entity_index`` over the ``wiki/`` folder a test built (athenaeum#3919).

    ``load_entity_index`` takes the store the pages live in, never a folder. A test that
    lays pages out under ``<root>/wiki`` indexes them through the store over ``<root>``:
    the one the test already holds open there (the ``store`` fixture, or a store the
    code under test opened), else a real test store opened with :func:`open_test_store`
    and closed when the test ends. The index carries that store, as one built by
    production code does.
    """
    return storage.load_entity_index(  # type: ignore[arg-type]
        wiki_store(wiki), surfaces, reader=reader
    )


def root_store(root: Path) -> StorageFacade:
    """The store over the knowledge root *root* a test built (athenaeum#3919).

    The one the test already holds open there (the ``store`` fixture, or a store the
    code under test opened), else a real test store opened with :func:`open_test_store`
    and closed when the test ends. For an entry point that takes the store, never the
    folder (``recall_service.entity_read``).
    """
    store = _live_store_over(Path(root))
    if store is None:
        store = open_test_store(Path(root))
        _INDEX_STORES.append(store)
    return store


def callers_store(root: Path, config: dict) -> StorageFacade:
    """A library caller's own store over *root* that grants every vault read itself.

    What a test hands ``mcp_server.create_server`` when it asserts the SERVER's per-vault
    check: every store open over a root is asked about a read on it, so a caller's store
    with no grant check refuses every request principal whatever the server's store
    answers. With this one only the server's store can refuse. Closed like
    :func:`root_store`'s.
    """
    facade = storage.open_facade(
        config,
        root,
        vault_read_allowed=lambda _caller, _vault: True,
        class_read_policy_unrestricted=True,
    )
    _INDEX_STORES.append(facade)
    return facade


def wiki_store(wiki: Path) -> StorageFacade:
    """:func:`root_store` for the ``<root>/wiki`` folder a test laid pages out in.

    For an entry point that takes the store whose default wiki holds the pages, never
    the wiki folder (``recall_service.recall_search``).
    """
    return root_store(location_root(Path(wiki)))


def close_index_stores() -> None:
    """Close every store :func:`wiki_index` and :func:`root_store` opened.

    ``tests/conftest.py`` runs it after each test.
    """
    while _INDEX_STORES:
        storage.close_facade(_INDEX_STORES.pop())


def run_roots(ctx: Any, *, store: storage.StorageFacade | None = None) -> Any:
    """Give a run context a test built itself what :func:`athenaeum.librarian.run` sets.

    athenaeum#3919: the librarian's ``run_wiki``, ``run_raw`` and ``run_knowledge_store``
    no longer turn a context's folders into stores; they read ``knowledge_res``,
    ``wiki_res`` and ``raw_res``, which ``run()`` always sets. A test that builds a
    ``RunContext`` (or a stand-in with its root attributes) gets, for each folder it has,
    the store the test already holds open over that root, else an :func:`unopened_store`
    over it. Returns *ctx*. A field already set is kept.

    Given *store*, the fields name that store and its default locations, as ``run()``
    sets them from the store its caller hands it; a test that pins which code opens the
    first store passes one built before its recording starts. Resolution is eager, so a
    test that reassigns a root afterwards calls this again with the field cleared.
    """
    for field, root, location in (
        ("knowledge_res", "knowledge_root", None),
        ("wiki_res", "wiki_root", storage.DEFAULT_ADAPTER_NAME),
        ("raw_res", "raw_root", storage.DEFAULT_ADAPTER_NAME),
    ):
        if getattr(ctx, field, None) is not None:
            continue
        if store is not None:
            setattr(ctx, field, storage.Resolved(store, location))
            continue
        folder = getattr(ctx, root, None)
        if folder is not None:
            base = Path(folder) if location is None else location_root(Path(folder))
            found = _live_store_over(base) or unopened_store(base)
            setattr(ctx, field, storage.Resolved(found, location))
    return ctx
