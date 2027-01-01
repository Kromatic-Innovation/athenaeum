# SPDX-License-Identifier: Apache-2.0
"""Which raw files a caller of the server is shown (athenaeum#4486).

``recall`` and the listing of entities also find raw files: memory files, and notes that wait
to be compiled. One that a privacy rule for whole pages picks, or whose type is kept outside
the index (athenaeum#3174), is shown to those who may read the store it belongs in, as its
page would be. Its readers ask here before they rank, count or cut anything.

Under ``privacy.labels`` with an order (athenaeum#4490), a file stricter than text with no
label, or whose label cannot be told, or that waits for the private location, is shown to those
who may read ``private_part.store``. A page rule that picks the file comes first.

A raw file that says no label is shown, also while a rule for a label keeps it out of commits
because its page may turn out to be private, as long as this machine has the list of what its
runs found. Once a run has found that a note is about a
private page, or needs a private store that is away, it is shown to those who may read every
private store.

Layering: tier 4, records.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.config_core import UnusableConfig
from athenaeum.page_labels import PAGE_NOT_WRITTEN, POINTER_REFUSED, Labels, labels_of
from athenaeum.storage import IndexedRoot, as_indexed_surface
from athenaeum.stuck_ledger import (
    has_private_list,
    load_stuck_ledger,
    notes_about_private_pages,
)

__all__ = ["raw_files_shown"]

#: How much of a file is read for its frontmatter.
_HEAD_BYTES = 1 << 16


@functools.lru_cache(maxsize=1 << 16)
def _stores_of(
    path: str,
    stamp: Any,
    rules: Any,
    types: tuple[tuple[str, str], ...],
    labels: Labels | None,
    ref: str,
) -> frozenset[str] | None:
    """The private stores the file at *path*, whose stamp is *stamp*, belongs in by *rules*, by
    a type it says, of the *types* a setting keeps off the index, or by the order of *labels*;
    ``None`` when it cannot be read. *ref* is its path below the raw folder."""
    try:
        data = storage.read_file(path, _HEAD_BYTES)
        if data is not None and len(data) >= _HEAD_BYTES:
            data = storage.read_file(path)  # the frontmatter may go on, and have the label
    except (OSError, storage.local.LocalRefusal, storage.BackendKeyError):
        return None
    if data is None:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:  # nobody can tell what it says it is
        return frozenset({*(rule.store for rule in rules.rules), *(to for _kind, to in types)})
    picked = storage.raw_file_rules(rules, Path(path).name, text)
    said, readable = storage.raw_file_types(ref, text)
    named = {*(rule.store for rule in picked), *(to for kind, to in types if kind in said)}
    if not named and not readable:
        # It may say any type, and is kept out of commits for that when it is compiled.
        named.update(to for _kind, to in types)
    # A type or a page rule comes before the order of labels, as in the compile.
    if not named and labels is not None and labels.restricts(labels.read(text)):
        named.add(labels.store)
    return frozenset(named)


def _folders(indexed_roots: Iterable[IndexedRoot]) -> dict[str, Path]:
    return {s.prefix: s.root for s in map(as_indexed_surface, indexed_roots) if s.intake}


def raw_files_shown(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    indexed_roots: Iterable[IndexedRoot],
    *,
    private_notes: bool = True,
) -> Callable[[str], bool] | None:
    """Whether the ambient caller is shown the indexed file with a given name; ``None`` when
    no private store keeps any from them. A name outside the raw folders is always shown.
    Without *private_notes* the caller is shown none of any private store, whatever the store
    itself says: one without an ``access:`` policy refuses nobody."""
    if isinstance(config, UnusableConfig):  # nobody knows which notes the rules keep back
        return lambda name: name.partition("/")[0] not in _folders(indexed_roots)
    rules = storage.label_rules(config)
    try:
        labels = labels_of(config)
    except storage.StorageConfigError:
        return lambda name: name.partition("/")[0] not in _folders(indexed_roots)
    try:
        types = tuple(sorted(storage.types_off_the_index(config).items()))
    except storage.StorageConfigError:
        types = ()  # settings that cannot be read are reported elsewhere
    named = {*storage.whole_page_stores(store, config), *(to for _kind, to in types)}
    closed = {n for n in named if not private_notes or store.would_refuse_read(n)}
    label_closed = labels is not None and (
        not private_notes or store.would_refuse_read(labels.store)
    )
    if not closed and not label_closed:
        return None
    ledger = load_stuck_ledger(store)
    waiting = set(notes_about_private_pages(ledger)) if closed else set()
    # Without the list of this machine nobody knows which notes a run found to be about a
    # private page: until the next run no note is shown, only memory files are. A label is
    # read from the note itself and needs no list.
    known = not closed or has_private_list(store)
    if labels is not None and label_closed:
        closed.add(labels.store)
        waiting |= {
            ref
            for ref, entry in ledger.items()
            if entry.get("last_error") in ("NotPlacedError", POINTER_REFUSED, PAGE_NOT_WRITTEN)
        }
    folders = _folders(indexed_roots)
    once: dict[Any, Any] = {}

    @functools.cache
    def listed(prefix: str, inner: str) -> tuple[Any, Any]:
        """The files of the folder *inner* of a raw folder, and the stamps that one listing
        gives of them."""
        view = storage.dir_view(folders[prefix] / inner)
        return view.files, view.pages.stamps() or {}

    @functools.cache
    def shown(name: str) -> bool:
        prefix, _, rest = name.partition("/")
        if not rest or prefix not in folders:
            return True
        path = folders[prefix] / rest
        if f"{prefix}/{path.name}" in waiting:
            return False
        if not known and "auto-memory" not in name.split("/"):
            return False
        try:
            with storage.scan_checks(once):
                files, stamps = listed(prefix, rest.rpartition("/")[0])
                stamp = stamps.get(path.name) or files.stamp(path.name)
                stores = _stores_of(str(path), stamp, rules, types, labels, name)
        except (OSError, storage.local.LocalRefusal, storage.BackendKeyError):
            return False
        return stores is not None and stores.isdisjoint(closed)

    return shown
