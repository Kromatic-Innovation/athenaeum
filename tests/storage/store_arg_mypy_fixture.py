# SPDX-License-Identifier: Apache-2.0
"""A module ``mypy`` is run over by ``test_store_arg_transition.py`` (athenaeum#3940).

Not collected by pytest (no ``test_`` prefix) and not in the repo's own ``mypy`` run,
whose ``files`` is ``src/athenaeum``. It is what a converted function looks like.
"""

from __future__ import annotations

from pathlib import Path

from athenaeum import storage
from athenaeum.storage.transition import LegacyWikiRoot, StoreArg


def converted(store: StoreArg, *, wiki_root: LegacyWikiRoot = None) -> object:
    return storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)


def callers(store: storage.StorageFacade) -> None:
    converted(Path("a"))  # a positional path is a StoreArg
    converted("a")
    converted(store)
    converted(store, wiki_root=Path("w"))  # the legacy keyword takes a path
