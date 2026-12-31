# SPDX-License-Identifier: Apache-2.0
"""Which raw files a caller of the server is shown (athenaeum#4486).

``recall`` and the listing of entities also find raw files: memory files, and notes that wait
to be compiled. One that a privacy rule for whole pages picks is shown to those who may read
the private store the rule names, as its page would be. Its readers ask here before they
rank, count or cut anything.

Under ``privacy.labels`` with an order (athenaeum#4490), a file stricter than text with no
label, or whose label cannot be told, or that waits for the private location, is shown to those
who may read ``private_part.store``. A page rule that picks the file comes first.

A raw file that says no label is shown, also while a rule for a label keeps it out of commits
because its page may turn out to be private. Once a run has found that a note is about a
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
from athenaeum.page_labels import PAGE_NOT_WRITTEN, POINTER_REFUSED, Labels, labels_of
from athenaeum.storage import IndexedRoot, as_indexed_surface
from athenaeum.stuck_ledger import load_stuck_ledger, notes_about_private_pages

__all__ = ["raw_files_shown"]

#: How much of a file is read for its frontmatter.
_HEAD_BYTES = 1 << 16


@functools.lru_cache(maxsize=1 << 16)
def _stores_of(
    path: str, stamp: Any, rules: Any, labels: Labels | None
) -> frozenset[str] | None:
    """The private stores the rules name for the file at *path*, whose stamp is *stamp*;
    ``None`` when it cannot be read."""
    try:
        data = storage.read_file(path, _HEAD_BYTES)
        if data is not None and len(data) >= _HEAD_BYTES:
            data = storage.read_file(path)  # the frontmatter may go on, and have the label
    except (OSError, storage.local.LocalRefusal, storage.BackendKeyError):
        return None
    if data is None:
        return None
    text = data.decode("utf-8", "replace")
    picked = storage.raw_file_rules(rules, Path(path).name, text)
    if not picked and labels is not None and labels.restricts(labels.read(text)):
        return frozenset({labels.store})
    return frozenset(rule.store for rule in picked)


def _folders(indexed_roots: Iterable[IndexedRoot]) -> dict[str, Path]:
    return {s.prefix: s.root for s in map(as_indexed_surface, indexed_roots) if s.intake}


def raw_files_shown(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    indexed_roots: Iterable[IndexedRoot],
) -> Callable[[str], bool] | None:
    """Whether the ambient caller is shown the indexed file with a given name; ``None`` when
    no private store keeps any from them. A name outside the raw folders is always shown."""
    rules = storage.label_rules(config)
    private = storage.whole_page_stores(store, config)
    closed = {name for name in private if store.read_refusal(name) is not None}
    try:
        labels = labels_of(config)
    except storage.StorageConfigError:
        return lambda name: name.partition("/")[0] not in _folders(indexed_roots)
    kept_closed = labels is not None and store.read_refusal(labels.store) is not None
    if not closed and not kept_closed:
        return None
    ledger = load_stuck_ledger(store)
    waiting = set(notes_about_private_pages(ledger)) if closed else set()
    if labels is not None and kept_closed:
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
        try:
            with storage.scan_checks(once):
                files, stamps = listed(prefix, rest.rpartition("/")[0])
                stamp = stamps.get(path.name) or files.stamp(path.name)
                stores = _stores_of(str(path), stamp, rules, labels)
        except (OSError, storage.local.LocalRefusal, storage.BackendKeyError):
            return False
        return stores is not None and stores.isdisjoint(closed)

    return shown
